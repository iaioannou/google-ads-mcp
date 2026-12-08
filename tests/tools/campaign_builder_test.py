# Copyright 2026 Google LLC.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Test cases for the create_search_campaign tool."""

import json
import unittest
from unittest.mock import MagicMock, patch

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from google.ads.googleads.client import GoogleAdsClient
from google.auth.credentials import AnonymousCredentials

from ads_mcp.config import ToolsConfig
from ads_mcp.coordinator import initialize_and_mount_tools
from ads_mcp.tools import campaign_builder as cb


def _kind(operation):
    """Name of the operation set on a proto-plus MutateOperation."""
    return type(operation).pb(operation).WhichOneof("operation")


def _headlines(n=3, pin_first=False):
    items = [cb.AdText(text=f"Headline {i}") for i in range(1, n + 1)]
    if pin_first:
        items[0].pin = 1
    return items


def _descriptions(n=2):
    return [cb.AdText(text=f"Description number {i}") for i in range(1, n + 1)]


def _ad(**overrides):
    base = dict(
        final_url="https://example.com/free",
        headlines=_headlines(3, pin_first=True),
        descriptions=_descriptions(2),
        path1="free",
        path2="trial",
    )
    base.update(overrides)
    return cb.ResponsiveSearchAd(**base)


def _group(**overrides):
    base = dict(
        name="Core",
        keywords=[
            cb.Keyword(text="free booking", match_type=cb.MatchType.EXACT),
            cb.Keyword(text="restaurant software"),
        ],
        negative_keywords=[cb.Keyword(text="jobs", match_type="BROAD")],
        ads=[_ad()],
    )
    base.update(overrides)
    return cb.AdGroup(**base)


def _kwargs(**overrides):
    base = dict(
        customer_id="111",
        campaign_name="Test - Search",
        daily_budget=20.0,
        bidding_strategy=cb.BiddingStrategy.MAXIMIZE_CONVERSIONS,
        target_cpa=115.0,
        location_ids=[2826],
        language_ids=[1000],
        ad_groups=[_group()],
    )
    base.update(overrides)
    return base


class TestCreateSearchCampaign(unittest.TestCase):
    """Tests for create_search_campaign."""

    @classmethod
    def setUpClass(cls):
        cls.real_client = GoogleAdsClient(
            credentials=AnonymousCredentials(),
            developer_token="fake-token",
            use_proto_plus=True,
        )

    def setUp(self):
        self.ads_service = MagicMock()
        self.client = MagicMock()
        self.client.get_type.side_effect = self.real_client.get_type
        self.client.enums = self.real_client.enums
        self.client.get_service.side_effect = lambda name, **kw: {
            "GoogleAdsService": self.ads_service
        }[name]
        patcher = patch(
            "ads_mcp.utils.get_googleads_client", return_value=self.client
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def _propose(self, **overrides):
        return json.loads(
            cb.create_search_campaign(validate_only=True, **_kwargs(**overrides))
        )

    def _last_request(self):
        return self.ads_service.mutate.call_args.kwargs["request"]

    # ---- propose ----

    def test_propose_returns_review_list_and_commits_nothing(self):
        out = self._propose()
        self.assertEqual(out["status"], "PROPOSED")
        self.assertTrue(out["checksum"])
        self.ads_service.mutate.assert_called_once()
        self.assertTrue(self._last_request().validate_only)

        text = json.dumps(out["change_items"])
        for expected in (
            "PAUSED",
            "Headline 1 [pin 1]",
            "Description number 2",
            "[free booking]",
            '\\"restaurant software\\"',
            "jobs",
            "https://example.com/free",
            "free/trial",
        ):
            self.assertIn(expected, text)

    def test_campaign_is_always_paused_and_search_only(self):
        self._propose(include_search_partners=False)
        ops = self._last_request().mutate_operations
        campaign = next(
            o.campaign_operation.create
            for o in ops
            if o.campaign_operation.create.name
        )
        enums = self.real_client.enums
        self.assertEqual(campaign.status, enums.CampaignStatusEnum.PAUSED)
        self.assertEqual(
            campaign.advertising_channel_type,
            enums.AdvertisingChannelTypeEnum.SEARCH,
        )
        self.assertTrue(campaign.network_settings.target_google_search)
        self.assertFalse(campaign.network_settings.target_search_network)
        self.assertFalse(campaign.network_settings.target_content_network)
        self.assertEqual(
            campaign.contains_eu_political_advertising,
            enums.EuPoliticalAdvertisingStatusEnum.DOES_NOT_CONTAIN_EU_POLITICAL_ADVERTISING,
        )

    def test_budget_and_bidding_micros(self):
        self._propose(daily_budget=12.5, target_cpa=115.0)
        ops = self._last_request().mutate_operations
        budget = next(
            o.campaign_budget_operation.create
            for o in ops
            if o.campaign_budget_operation.create.amount_micros
        )
        self.assertEqual(budget.amount_micros, 12_500_000)
        self.assertFalse(budget.explicitly_shared)
        campaign = next(
            o.campaign_operation.create
            for o in ops
            if o.campaign_operation.create.name
        )
        self.assertEqual(
            campaign.maximize_conversions.target_cpa_micros, 115_000_000
        )
        self.assertEqual(campaign.campaign_budget, budget.resource_name)

    def test_maximize_conversions_without_target_still_sets_strategy(self):
        self._propose(target_cpa=None)
        campaign = next(
            o.campaign_operation.create
            for o in self._last_request().mutate_operations
            if o.campaign_operation.create.name
        )
        which = type(campaign).pb(campaign).WhichOneof(
            "campaign_bidding_strategy"
        )
        self.assertEqual(which, "maximize_conversions")

    def test_targeting_keywords_and_ads_are_built(self):
        self._propose(
            excluded_location_ids=[2840],
            campaign_negative_keywords=[cb.Keyword(text="cheap")],
        )
        ops = self._last_request().mutate_operations
        campaign_criteria = [
            o.campaign_criterion_operation.create
            for o in ops
            if _kind(o) == "campaign_criterion_operation"
        ]
        self.assertEqual(
            sorted(
                c.location.geo_target_constant
                for c in campaign_criteria
                if c.location.geo_target_constant
            ),
            ["geoTargetConstants/2826", "geoTargetConstants/2840"],
        )
        self.assertTrue(
            any(
                c.negative and c.location.geo_target_constant.endswith("2840")
                for c in campaign_criteria
            )
        )
        self.assertTrue(
            any(
                c.language.language_constant == "languageConstants/1000"
                for c in campaign_criteria
            )
        )
        self.assertTrue(
            any(c.negative and c.keyword.text == "cheap" for c in campaign_criteria)
        )

        group_criteria = [
            o.ad_group_criterion_operation.create
            for o in ops
            if _kind(o) == "ad_group_criterion_operation"
        ]
        exact = self.real_client.enums.KeywordMatchTypeEnum.EXACT
        self.assertTrue(
            any(
                c.keyword.text == "free booking"
                and c.keyword.match_type == exact
                for c in group_criteria
            )
        )
        self.assertTrue(
            any(c.negative and c.keyword.text == "jobs" for c in group_criteria)
        )

        ad = next(
            o.ad_group_ad_operation.create
            for o in ops
            if _kind(o) == "ad_group_ad_operation"
        )
        rsa = ad.ad.responsive_search_ad
        self.assertEqual(len(rsa.headlines), 3)
        self.assertEqual(
            rsa.headlines[0].pinned_field,
            self.real_client.enums.ServedAssetFieldTypeEnum.HEADLINE_1,
        )
        self.assertEqual(rsa.path1, "free")
        self.assertEqual(list(ad.ad.final_urls), ["https://example.com/free"])

    def test_sitelinks_and_callouts_are_linked_to_campaign(self):
        self._propose(
            sitelinks=[
                cb.Sitelink(
                    link_text="Pricing",
                    final_url="https://example.com/pricing",
                    description1="Simple plans",
                    description2="Cancel anytime",
                )
            ],
            callouts=["Free trial"],
        )
        ops = self._last_request().mutate_operations
        links = [
            o.campaign_asset_operation.create
            for o in ops
            if _kind(o) == "campaign_asset_operation"
        ]
        self.assertEqual(len(links), 2)
        assets = [
            o.asset_operation.create
            for o in ops
            if _kind(o) == "asset_operation"
        ]
        self.assertEqual(assets[0].sitelink_asset.link_text, "Pricing")
        self.assertEqual(assets[1].callout_asset.callout_text, "Free trial")
        self.assertEqual(
            {a.resource_name for a in assets}, {l.asset for l in links}
        )

    # ---- confirm ----

    def test_commit_requires_matching_checksum(self):
        checksum = self._propose()["checksum"]
        self.ads_service.mutate.reset_mock()

        with self.assertRaises(ToolError):
            cb.create_search_campaign(
                validate_only=False, checksum=None, **_kwargs()
            )
        with self.assertRaises(ToolError):
            cb.create_search_campaign(
                validate_only=False,
                checksum="0" * 64,
                **_kwargs(daily_budget=21.0),
            )
        with self.assertRaises(ToolError):
            cb.create_search_campaign(
                validate_only=False,
                checksum=checksum,
                **_kwargs(daily_budget=21.0),
            )
        self.ads_service.mutate.assert_not_called()

    def test_changing_ad_copy_changes_checksum(self):
        first = self._propose()["checksum"]
        changed = _ad()
        changed.headlines[1].text = "A different headline"
        second = self._propose(ad_groups=[_group(ads=[changed])])["checksum"]
        self.assertNotEqual(first, second)

    def test_commit_creates_and_reports_campaign_id(self):
        checksum = self._propose()["checksum"]
        self.ads_service.mutate.reset_mock()

        other = MagicMock()
        other.campaign_result.resource_name = ""
        camp = MagicMock()
        camp.campaign_result.resource_name = "customers/111/campaigns/777"
        self.ads_service.mutate.return_value = MagicMock(
            mutate_operation_responses=[other, camp]
        )

        result = cb.create_search_campaign(
            validate_only=False, checksum=checksum, **_kwargs()
        )
        self.assertIn("PAUSED", result)
        self.assertIn("ID 777", result)
        self.assertIn("1 ad group(s)", result)
        self.ads_service.mutate.assert_called_once()
        request = self._last_request()
        self.assertFalse(request.validate_only)
        self.assertFalse(request.partial_failure)

    # ---- validation ----

    def test_rejected_inputs(self):
        long_headline = _headlines(3)
        long_headline[0].text = "x" * 31
        long_description = _descriptions(2)
        long_description[0].text = "y" * 91
        dup_headlines = _headlines(3)
        dup_headlines[1].text = "headline 1"
        bad_pin = _headlines(3)
        bad_pin[0].pin = 4

        cases = {
            "headline too long": dict(
                ad_groups=[_group(ads=[_ad(headlines=long_headline)])]
            ),
            "too few headlines": dict(
                ad_groups=[_group(ads=[_ad(headlines=_headlines(2))])]
            ),
            "too many headlines": dict(
                ad_groups=[_group(ads=[_ad(headlines=_headlines(16))])]
            ),
            "description too long": dict(
                ad_groups=[_group(ads=[_ad(descriptions=long_description)])]
            ),
            "too few descriptions": dict(
                ad_groups=[_group(ads=[_ad(descriptions=_descriptions(1))])]
            ),
            "duplicate headline": dict(
                ad_groups=[_group(ads=[_ad(headlines=dup_headlines)])]
            ),
            "bad pin": dict(ad_groups=[_group(ads=[_ad(headlines=bad_pin)])]),
            "path2 without path1": dict(
                ad_groups=[_group(ads=[_ad(path1=None, path2="x")])]
            ),
            "bad url": dict(
                ad_groups=[_group(ads=[_ad(final_url="example.com")])]
            ),
            "budget over cap": dict(daily_budget=101.0),
            "zero budget": dict(daily_budget=0),
            "no location": dict(location_ids=[]),
            "no language": dict(language_ids=[]),
            "no ad groups": dict(ad_groups=[]),
            "group without keywords": dict(ad_groups=[_group(keywords=[])]),
            "group without ads": dict(ad_groups=[_group(ads=[])]),
            "duplicate group": dict(ad_groups=[_group(), _group()]),
            "target cpa missing": dict(
                bidding_strategy=cb.BiddingStrategy.TARGET_CPA, target_cpa=None
            ),
            "target cpa on manual cpc": dict(
                bidding_strategy=cb.BiddingStrategy.MANUAL_CPC
            ),
            "roas on cpa strategy": dict(target_roas=3.0),
            "ceiling on wrong strategy": dict(max_cpc_ceiling=2.0),
            "keyword with brackets": dict(
                ad_groups=[
                    _group(keywords=[cb.Keyword(text="[free booking]")])
                ]
            ),
            "cpc bid on conversions strategy": dict(
                ad_groups=[_group(cpc_bid=1.0)]
            ),
            "overlapping location": dict(excluded_location_ids=[2826]),
            "end before start": dict(
                start_date="2026-12-20", end_date="2026-12-10"
            ),
            "bad date": dict(start_date="20/12/2026"),
            "sitelink description mismatch": dict(
                sitelinks=[
                    cb.Sitelink(
                        link_text="Pricing",
                        final_url="https://example.com/p",
                        description1="Only one line",
                    )
                ]
            ),
            "callout too long": dict(callouts=["z" * 26]),
        }
        for label, overrides in cases.items():
            with self.subTest(label):
                self.ads_service.mutate.reset_mock()
                with self.assertRaises(ToolError):
                    cb.create_search_campaign(
                        validate_only=True, **_kwargs(**overrides)
                    )
                self.ads_service.mutate.assert_not_called()

    def test_budget_cap_can_be_raised_explicitly(self):
        out = self._propose(daily_budget=150.0, max_daily_budget=200.0)
        self.assertEqual(out["status"], "PROPOSED")

    def test_api_validation_error_blocks_proposal(self):
        self.ads_service.mutate.side_effect = Exception("boom")
        with self.assertRaises(ToolError):
            cb.create_search_campaign(validate_only=True, **_kwargs())

    def test_manual_cpc_and_clicks_strategies(self):
        self._propose(
            bidding_strategy=cb.BiddingStrategy.MANUAL_CPC,
            target_cpa=None,
            ad_groups=[_group(cpc_bid=0.8)],
        )
        ops = self._last_request().mutate_operations
        group = next(
            o.ad_group_operation.create
            for o in ops
            if _kind(o) == "ad_group_operation"
        )
        self.assertEqual(group.cpc_bid_micros, 800_000)

        self._propose(
            bidding_strategy=cb.BiddingStrategy.MAXIMIZE_CLICKS,
            target_cpa=None,
            max_cpc_ceiling=1.5,
        )
        campaign = next(
            o.campaign_operation.create
            for o in self._last_request().mutate_operations
            if o.campaign_operation.create.name
        )
        self.assertEqual(campaign.target_spend.cpc_bid_ceiling_micros, 1_500_000)


class TestMounting(unittest.IsolatedAsyncioTestCase):
    """The tool must be exposed on the campaigns namespace."""

    @patch("ads_mcp.config.ToolsConfig.load")
    async def test_tool_is_mounted_under_campaigns(self, mock_load):
        mock_load.return_value = ToolsConfig({"namespaces": {"campaigns": True}})
        parent = FastMCP("Test Parent")
        initialize_and_mount_tools(parent)
        names = [t.name for t in await parent.list_tools()]
        self.assertIn("campaigns_create_search_campaign", names)
        self.assertIn("campaigns_update_campaign_bidding", names)


if __name__ == "__main__":
    unittest.main()
