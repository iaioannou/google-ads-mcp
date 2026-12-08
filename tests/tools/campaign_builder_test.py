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

"""Test cases for the campaign creation tools."""

import json
import unittest
from unittest.mock import MagicMock, patch

from fastmcp.exceptions import ToolError
from google.ads.googleads.client import GoogleAdsClient
from google.auth.credentials import AnonymousCredentials

from ads_mcp.tools import campaign_builder as cb

H = ["Headline one", "Headline two", "Headline three"]
D = ["Description number one here", "Description number two here"]


def _search_groups():
    return [
        cb.SearchAdGroup(
            name="Brand",
            keywords=[cb.Keyword(text="tableo", match_type="EXACT")],
            ad=cb.ResponsiveSearchAd(
                final_url="https://example.com", headlines=H, descriptions=D
            ),
        )
    ]


def _text(long_headlines=("A long headline for the campaign",)):
    return cb.TextAssets(
        headlines=H,
        descriptions=D,
        long_headlines=list(long_headlines),
        business_name="Brand",
    )


def _images():
    return cb.ImageAssetIds(
        marketing_images=[11], square_marketing_images=[12], logos=[13]
    )


class TestCampaignBuilder(unittest.TestCase):
    """Tests the creation tools against a real proto client and mocked services."""

    @classmethod
    def setUpClass(cls):
        cls.real_client = GoogleAdsClient(
            credentials=AnonymousCredentials(),
            developer_token="fake-token",
            use_proto_plus=True,
        )

    def setUp(self):
        self.service = MagicMock()
        self.captured = []

        def mutate(request=None, **kwargs):
            self.captured.append(request)
            resp = MagicMock()
            resp.mutate_operation_responses = []
            return resp

        self.service.mutate.side_effect = mutate
        self.service.search.return_value = [
            self._asset_row(11, "IMAGE"),
            self._asset_row(12, "IMAGE"),
            self._asset_row(13, "IMAGE"),
            self._asset_row(21, "YOUTUBE_VIDEO"),
        ]
        p1 = patch.object(cb.utils, "get_googleads_client", return_value=self.real_client)
        p2 = patch.object(
            cb.utils, "get_googleads_service_from_client", return_value=self.service
        )
        p1.start()
        p2.start()
        self.addCleanup(p1.stop)
        self.addCleanup(p2.stop)

    @staticmethod
    def _asset_row(asset_id, type_name):
        row = MagicMock()
        row.asset.id = asset_id
        row.asset.type_.name = type_name
        return row

    def _propose(self, fn, **kwargs):
        out = json.loads(fn(validate_only=True, **kwargs))
        self.assertEqual(out["status"], "PROPOSED")
        return out

    def _ops(self):
        return list(self.captured[-1].mutate_operations)

    def _kinds(self):
        return [op._pb.WhichOneof("operation") for op in self._ops()]

    # ---------------- Search ----------------
    def _search_kwargs(self, **over):
        kw = dict(
            customer_id="111-222-3333",
            name="Test Search",
            daily_budget=20,
            ad_groups=_search_groups(),
            geo_target_ids=[2196],
            language_ids=[1000],
        )
        kw.update(over)
        return kw

    def test_search_propose_validates_whole_request_paused(self):
        out = self._propose(cb.create_search_campaign, **self._search_kwargs())
        self.assertTrue(out["checksum"])
        request = self.captured[-1]
        self.assertTrue(request.validate_only)
        self.assertFalse(request.partial_failure)
        kinds = self._kinds()
        self.assertEqual(kinds[0], "campaign_budget_operation")
        self.assertEqual(kinds[1], "campaign_operation")
        campaign = self._ops()[1].campaign_operation.create
        self.assertEqual(campaign.status.name, "PAUSED")
        self.assertEqual(campaign.advertising_channel_type.name, "SEARCH")
        self.assertEqual(
            campaign.contains_eu_political_advertising.name,
            "DOES_NOT_CONTAIN_EU_POLITICAL_ADVERTISING",
        )
        self.assertEqual(self._ops()[0].campaign_budget_operation.create.amount_micros, 20_000_000)
        ad_op = [o for o in self._ops() if o._pb.WhichOneof("operation") == "ad_group_ad_operation"][0]
        self.assertEqual(ad_op.ad_group_ad_operation.create.status.name, "PAUSED")

    def test_search_commit_requires_checksum_and_commits(self):
        kw = self._search_kwargs()
        out = self._propose(cb.create_search_campaign, **kw)
        with self.assertRaises(ToolError):
            cb.create_search_campaign(validate_only=False, **kw)
        result = cb.create_search_campaign(
            validate_only=False, checksum=out["checksum"], **kw
        )
        self.assertIn("PAUSED", result)
        self.assertFalse(self.captured[-1].validate_only)

    def test_search_checksum_changes_with_budget(self):
        a = self._propose(cb.create_search_campaign, **self._search_kwargs())
        with self.assertRaises(ToolError):
            cb.create_search_campaign(
                validate_only=False,
                checksum=a["checksum"],
                **self._search_kwargs(daily_budget=25),
            )

    def test_search_budget_guard(self):
        with self.assertRaises(ToolError):
            cb.create_search_campaign(**self._search_kwargs(daily_budget=5000))
        out = self._propose(
            cb.create_search_campaign,
            **self._search_kwargs(daily_budget=5000, max_daily_budget=6000),
        )
        self.assertTrue(out["checksum"])

    def test_search_text_validation(self):
        bad = _search_groups()
        bad[0].ad.headlines = ["x" * 31, "b", "c"]
        with self.assertRaises(ToolError):
            cb.create_search_campaign(**self._search_kwargs(ad_groups=bad))
        bad2 = _search_groups()
        bad2[0].ad.headlines = ["a", "b"]
        with self.assertRaises(ToolError):
            cb.create_search_campaign(**self._search_kwargs(ad_groups=bad2))
        bad3 = _search_groups()
        bad3[0].ad.final_url = "example.com"
        with self.assertRaises(ToolError):
            cb.create_search_campaign(**self._search_kwargs(ad_groups=bad3))

    def test_search_target_cpa_strategies(self):
        self._propose(
            cb.create_search_campaign,
            **self._search_kwargs(bidding_strategy="TARGET_CPA", target_cpa=12.5),
        )
        camp = self._ops()[1].campaign_operation.create
        self.assertEqual(camp.target_cpa.target_cpa_micros, 12_500_000)
        with self.assertRaises(ToolError):
            cb.create_search_campaign(**self._search_kwargs(bidding_strategy="TARGET_CPA"))
        with self.assertRaises(ToolError):
            cb.create_search_campaign(
                **self._search_kwargs(bidding_strategy="MAXIMIZE_CONVERSIONS", target_roas=3)
            )
        with self.assertRaises(ToolError):
            cb.create_search_campaign(**self._search_kwargs(bidding_strategy="TARGET_CPM"))

    def test_search_requires_geo_language_and_groups(self):
        with self.assertRaises(ToolError):
            cb.create_search_campaign(**self._search_kwargs(geo_target_ids=[]))
        with self.assertRaises(ToolError):
            cb.create_search_campaign(**self._search_kwargs(language_ids=[]))
        with self.assertRaises(ToolError):
            cb.create_search_campaign(**self._search_kwargs(ad_groups=[]))

    def test_search_negative_keywords_and_networks(self):
        self._propose(
            cb.create_search_campaign,
            **self._search_kwargs(
                campaign_negative_keywords=[cb.Keyword(text="free", match_type="BROAD")]
            ),
        )
        negs = [
            o.campaign_criterion_operation.create
            for o in self._ops()
            if o._pb.WhichOneof("operation") == "campaign_criterion_operation"
            and o.campaign_criterion_operation.create.negative
        ]
        self.assertEqual(len(negs), 1)
        camp = self._ops()[1].campaign_operation.create
        self.assertFalse(camp.network_settings.target_search_network)
        self.assertFalse(camp.network_settings.target_content_network)

    # ---------------- Performance Max ----------------
    def _pmax_kwargs(self, **over):
        kw = dict(
            customer_id="1112223333",
            name="Test PMax",
            daily_budget=30,
            asset_group_name="AG1",
            final_url="https://example.com",
            text=_text(),
            images=_images(),
            geo_target_ids=[2196],
            language_ids=[1000],
        )
        kw.update(over)
        return kw

    def test_pmax_propose(self):
        self._propose(
            cb.create_performance_max_campaign,
            **self._pmax_kwargs(search_themes=["silver jewelry"]),
        )
        kinds = self._kinds()
        self.assertIn("asset_group_operation", kinds)
        self.assertIn("asset_group_signal_operation", kinds)
        camp = self._ops()[1].campaign_operation.create
        self.assertEqual(camp.advertising_channel_type.name, "PERFORMANCE_MAX")
        self.assertEqual(camp.status.name, "PAUSED")
        self.assertEqual(camp.maximize_conversion_value.target_roas, 0)
        links = [
            o.asset_group_asset_operation.create.field_type.name
            for o in self._ops()
            if o._pb.WhichOneof("operation") == "asset_group_asset_operation"
        ]
        for needed in ("HEADLINE", "LONG_HEADLINE", "DESCRIPTION", "BUSINESS_NAME", "MARKETING_IMAGE", "SQUARE_MARKETING_IMAGE", "LOGO"):
            self.assertIn(needed, links)
        ag = [o for o in self._ops() if o._pb.WhichOneof("operation") == "asset_group_operation"][0]
        self.assertEqual(ag.asset_group_operation.create.status.name, "PAUSED")

    def test_pmax_requires_images_and_text(self):
        with self.assertRaises(ToolError):
            cb.create_performance_max_campaign(
                **self._pmax_kwargs(images=cb.ImageAssetIds(marketing_images=[11]))
            )
        with self.assertRaises(ToolError):
            cb.create_performance_max_campaign(**self._pmax_kwargs(text=_text(long_headlines=())))

    def test_pmax_long_description_rule(self):
        t = _text()
        t.descriptions = ["d" * 80, "e" * 80]
        with self.assertRaises(ToolError):
            cb.create_performance_max_campaign(**self._pmax_kwargs(text=t))

    def test_pmax_missing_or_wrong_asset(self):
        self.service.search.return_value = [self._asset_row(11, "IMAGE")]
        with self.assertRaises(ToolError) as ctx:
            cb.create_performance_max_campaign(**self._pmax_kwargs())
        self.assertIn("not found", str(ctx.exception))
        self.service.search.return_value = [
            self._asset_row(11, "IMAGE"),
            self._asset_row(12, "IMAGE"),
            self._asset_row(13, "TEXT"),
        ]
        with self.assertRaises(ToolError) as ctx:
            cb.create_performance_max_campaign(**self._pmax_kwargs())
        self.assertIn("expected IMAGE", str(ctx.exception))

    def test_pmax_retail_merchant(self):
        self._propose(
            cb.create_performance_max_campaign,
            **self._pmax_kwargs(merchant_id=987654, feed_label="CY"),
        )
        camp = self._ops()[1].campaign_operation.create
        self.assertEqual(camp.shopping_setting.merchant_id, 987654)

    def test_pmax_url_expansion_opt_out(self):
        self._propose(
            cb.create_performance_max_campaign,
            **self._pmax_kwargs(url_expansion_opt_out=True),
        )
        camp = self._ops()[1].campaign_operation.create
        settings = list(camp.asset_automation_settings)
        self.assertEqual(len(settings), 1)
        self.assertEqual(settings[0].asset_automation_status.name, "OPTED_OUT")

    def test_pmax_disallows_manual_cpc(self):
        with self.assertRaises(ToolError):
            cb.create_performance_max_campaign(**self._pmax_kwargs(bidding_strategy="MANUAL_CPC"))

    # ---------------- Demand Gen ----------------
    def _dg_kwargs(self, **over):
        kw = dict(
            customer_id="1112223333",
            name="Test DG",
            daily_budget=15,
            ad_group_name="AG",
            final_url="https://example.com",
            text=_text(),
            images=_images(),
            geo_target_ids=[2196],
            language_ids=[1000],
        )
        kw.update(over)
        return kw

    def test_demand_gen_propose(self):
        self._propose(cb.create_demand_gen_campaign, **self._dg_kwargs(call_to_action="shop now"))
        camp = self._ops()[1].campaign_operation.create
        self.assertEqual(camp.advertising_channel_type.name, "DEMAND_GEN")
        ad = [o for o in self._ops() if o._pb.WhichOneof("operation") == "ad_group_ad_operation"][0]
        multi = ad.ad_group_ad_operation.create.ad.demand_gen_multi_asset_ad
        self.assertEqual(len(multi.headlines), 3)
        self.assertEqual(len(multi.logo_images), 1)
        self.assertEqual(multi.call_to_action_text, "SHOP_NOW")

    def test_demand_gen_needs_logo_and_image(self):
        with self.assertRaises(ToolError):
            cb.create_demand_gen_campaign(**self._dg_kwargs(images=cb.ImageAssetIds(marketing_images=[11])))
        with self.assertRaises(ToolError):
            cb.create_demand_gen_campaign(**self._dg_kwargs(images=cb.ImageAssetIds(logos=[13])))
        with self.assertRaises(ToolError):
            cb.create_demand_gen_campaign(**self._dg_kwargs(call_to_action="NOT_A_CTA"))

    # ---------------- Display ----------------
    def test_display_propose(self):
        self._propose(
            cb.create_display_campaign,
            customer_id="1112223333",
            name="Test Display",
            daily_budget=10,
            ad_group_name="AG",
            final_url="https://example.com",
            text=_text(),
            images=_images(),
            geo_target_ids=[2196],
            language_ids=[1000],
        )
        camp = self._ops()[1].campaign_operation.create
        self.assertEqual(camp.advertising_channel_type.name, "DISPLAY")
        self.assertTrue(camp.network_settings.target_content_network)
        ag = [o for o in self._ops() if o._pb.WhichOneof("operation") == "ad_group_operation"][0]
        self.assertEqual(ag.ad_group_operation.create.type_.name, "DISPLAY_STANDARD")

    def test_display_needs_one_long_headline(self):
        with self.assertRaises(ToolError):
            cb.create_display_campaign(
                customer_id="1",
                name="x",
                daily_budget=10,
                ad_group_name="AG",
                final_url="https://example.com",
                text=_text(long_headlines=("one long headline", "two long headline")),
                images=_images(),
                geo_target_ids=[2196],
                language_ids=[1000],
            )

    # ---------------- Shopping ----------------
    def test_shopping_propose(self):
        self._propose(
            cb.create_shopping_campaign,
            customer_id="1112223333",
            name="Test Shopping",
            daily_budget=10,
            merchant_id=555,
            ad_group_name="All products",
            geo_target_ids=[2196],
            language_ids=[1000],
            cpc_bid=0.4,
        )
        camp = self._ops()[1].campaign_operation.create
        self.assertEqual(camp.advertising_channel_type.name, "SHOPPING")
        self.assertEqual(camp.shopping_setting.merchant_id, 555)
        crit = [o for o in self._ops() if o._pb.WhichOneof("operation") == "ad_group_criterion_operation"][0]
        self.assertEqual(crit.ad_group_criterion_operation.create.listing_group.type_.name, "UNIT")
        self.assertEqual(crit.ad_group_criterion_operation.create.cpc_bid_micros, 400_000)

    def test_shopping_manual_cpc_needs_bid(self):
        with self.assertRaises(ToolError):
            cb.create_shopping_campaign(
                customer_id="1",
                name="x",
                daily_budget=10,
                merchant_id=555,
                ad_group_name="AG",
                geo_target_ids=[2196],
                language_ids=[1000],
            )

    # ---------------- Video ----------------
    def test_video_propose(self):
        self._propose(
            cb.create_video_campaign,
            customer_id="1112223333",
            name="Test Video",
            daily_budget=10,
            ad_group_name="AG",
            final_url="https://example.com",
            video_asset_ids=[21],
            headlines=["Short headline"],
            long_headlines=["A longer headline for the video"],
            descriptions=["A description line"],
            business_name="Brand",
            geo_target_ids=[2196],
            language_ids=[1000],
            call_to_action="Learn more",
        )
        camp = self._ops()[1].campaign_operation.create
        self.assertEqual(camp.advertising_channel_type.name, "VIDEO")
        ad = [o for o in self._ops() if o._pb.WhichOneof("operation") == "ad_group_ad_operation"][0]
        vra = ad.ad_group_ad_operation.create.ad.video_responsive_ad
        self.assertEqual(len(vra.videos), 1)

    def test_video_asset_must_be_youtube(self):
        with self.assertRaises(ToolError):
            cb.create_video_campaign(
                customer_id="1",
                name="x",
                daily_budget=10,
                ad_group_name="AG",
                final_url="https://example.com",
                video_asset_ids=[11],
                headlines=["h"],
                long_headlines=["long headline"],
                descriptions=["d"],
                business_name="Brand",
                geo_target_ids=[2196],
                language_ids=[1000],
            )

    # ---------------- Safety ----------------
    def test_nothing_enabled_and_no_remove(self):
        src = open(cb.__file__).read()
        self.assertNotIn(".remove", src)
        self.assertNotIn("ENABLED\n    campaign", src)
        self.assertNotIn("CampaignStatusEnum.ENABLED", src)


if __name__ == "__main__":
    unittest.main()
