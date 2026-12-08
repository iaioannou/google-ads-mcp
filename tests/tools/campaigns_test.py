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

"""Test cases for the campaign editing tools."""

import json
import unittest
from unittest.mock import MagicMock, patch

from fastmcp.exceptions import ToolError
from google.ads.googleads.client import GoogleAdsClient
from google.auth.credentials import AnonymousCredentials

from ads_mcp.tools import campaigns


def _campaign(
    strategy="MAXIMIZE_CONVERSIONS",
    status="ENABLED",
    portfolio="",
    cpa_micros=0,
    max_conv_cpa_micros=110_000_000,
    roas=0.0,
    max_value_roas=0.0,
    budget="customers/111/campaignBudgets/9",
):
    camp = MagicMock()
    camp.name = "Worldwide - Search 'Free'"
    camp.status.name = status
    camp.bidding_strategy_type.name = strategy
    camp.bidding_strategy = portfolio
    camp.target_cpa.target_cpa_micros = cpa_micros
    camp.maximize_conversions.target_cpa_micros = max_conv_cpa_micros
    camp.target_roas.target_roas = roas
    camp.maximize_conversion_value.target_roas = max_value_roas
    camp.campaign_budget = budget
    return camp


class TestCampaigns(unittest.TestCase):
    """Tests for update_campaign_bidding, update_campaign_budget, set_campaign_status."""

    @classmethod
    def setUpClass(cls):
        cls.real_client = GoogleAdsClient(
            credentials=AnonymousCredentials(),
            developer_token="fake-token",
            use_proto_plus=True,
        )

    def setUp(self):
        self.campaign_service = MagicMock()
        self.budget_service = MagicMock()
        self.ads_service = MagicMock()
        self.client = MagicMock()
        self.client.get_type.side_effect = self.real_client.get_type
        self.client.enums = self.real_client.enums

        def get_service(name, **kwargs):
            return {
                "CampaignService": self.campaign_service,
                "CampaignBudgetService": self.budget_service,
                "GoogleAdsService": self.ads_service,
            }[name]

        self.client.get_service.side_effect = get_service
        patcher = patch(
            "ads_mcp.utils.get_googleads_client", return_value=self.client
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def _set_campaign(self, camp):
        row = MagicMock()
        row.campaign = camp
        self.ads_service.search.return_value = iter([row])

    def _propose(self, tool, **kwargs):
        return json.loads(tool(validate_only=True, **kwargs))

    # ---- bidding ----

    def test_bidding_propose_shows_old_and_new(self):
        self._set_campaign(_campaign())
        out = self._propose(
            campaigns.update_campaign_bidding,
            customer_id="111",
            campaign_id="222",
            target_cpa=132.0,
        )
        self.assertEqual(out["status"], "PROPOSED")
        item = out["change_items"][0]
        self.assertIn("132", item["value_readable"])
        self.assertIn("+20.0%", item["value_readable"])
        self.assertEqual(item["original_value_readable"], "110")
        self.campaign_service.mutate_campaigns.assert_called_once()
        request = self.campaign_service.mutate_campaigns.call_args.kwargs[
            "request"
        ]
        self.assertTrue(request.validate_only)
        op = request.operations[0]
        self.assertEqual(
            op.update.maximize_conversions.target_cpa_micros, 132_000_000
        )
        self.assertEqual(
            list(op.update_mask.paths),
            ["maximize_conversions.target_cpa_micros"],
        )

    def test_bidding_commit_requires_checksum(self):
        self._set_campaign(_campaign())
        with self.assertRaises(ToolError):
            campaigns.update_campaign_bidding(
                customer_id="111",
                campaign_id="222",
                target_cpa=132.0,
                validate_only=False,
            )
        self.campaign_service.mutate_campaigns.assert_not_called()

    def test_bidding_commit_with_checksum(self):
        self._set_campaign(_campaign())
        out = self._propose(
            campaigns.update_campaign_bidding,
            customer_id="111",
            campaign_id="222",
            target_cpa=132.0,
        )
        self._set_campaign(_campaign())
        msg = campaigns.update_campaign_bidding(
            customer_id="111",
            campaign_id="222",
            target_cpa=132.0,
            validate_only=False,
            checksum=out["checksum"],
        )
        self.assertIn("from 110 to 132", msg)
        request = self.campaign_service.mutate_campaigns.call_args.kwargs[
            "request"
        ]
        self.assertFalse(request.validate_only)

    def test_bidding_checksum_breaks_if_campaign_changed(self):
        self._set_campaign(_campaign())
        out = self._propose(
            campaigns.update_campaign_bidding,
            customer_id="111",
            campaign_id="222",
            target_cpa=132.0,
        )
        # Someone changed the target in Google Ads in the meantime.
        self._set_campaign(_campaign(max_conv_cpa_micros=120_000_000))
        with self.assertRaises(ToolError):
            campaigns.update_campaign_bidding(
                customer_id="111",
                campaign_id="222",
                target_cpa=132.0,
                validate_only=False,
                checksum=out["checksum"],
            )

    def test_bidding_large_change_refused(self):
        self._set_campaign(_campaign())
        with self.assertRaises(ToolError) as ctx:
            campaigns.update_campaign_bidding(
                customer_id="111", campaign_id="222", target_cpa=1100.0
            )
        self.assertIn("max_change_pct", str(ctx.exception))

    def test_bidding_large_change_allowed_when_raised(self):
        self._set_campaign(_campaign())
        out = self._propose(
            campaigns.update_campaign_bidding,
            customer_id="111",
            campaign_id="222",
            target_cpa=330.0,
            max_change_pct=250,
        )
        self.assertEqual(out["status"], "PROPOSED")

    def test_bidding_requires_exactly_one_target(self):
        self._set_campaign(_campaign())
        with self.assertRaises(ToolError):
            campaigns.update_campaign_bidding(
                customer_id="111", campaign_id="222"
            )
        with self.assertRaises(ToolError):
            campaigns.update_campaign_bidding(
                customer_id="111",
                campaign_id="222",
                target_cpa=100.0,
                target_roas=3.0,
            )

    def test_bidding_wrong_strategy_for_target(self):
        self._set_campaign(_campaign(strategy="MAXIMIZE_CONVERSIONS"))
        with self.assertRaises(ToolError):
            campaigns.update_campaign_bidding(
                customer_id="111", campaign_id="222", target_roas=3.0
            )

    def test_bidding_portfolio_strategy_refused(self):
        self._set_campaign(
            _campaign(portfolio="customers/111/biddingStrategies/5")
        )
        with self.assertRaises(ToolError) as ctx:
            campaigns.update_campaign_bidding(
                customer_id="111", campaign_id="222", target_cpa=120.0
            )
        self.assertIn("portfolio", str(ctx.exception))

    def test_bidding_target_cpa_strategy(self):
        self._set_campaign(
            _campaign(
                strategy="TARGET_CPA",
                cpa_micros=50_000_000,
                max_conv_cpa_micros=0,
            )
        )
        self._propose(
            campaigns.update_campaign_bidding,
            customer_id="111",
            campaign_id="222",
            target_cpa=55.0,
        )
        op = self.campaign_service.mutate_campaigns.call_args.kwargs[
            "request"
        ].operations[0]
        self.assertEqual(op.update.target_cpa.target_cpa_micros, 55_000_000)
        self.assertEqual(
            list(op.update_mask.paths), ["target_cpa.target_cpa_micros"]
        )

    def test_bidding_target_roas_strategy(self):
        self._set_campaign(_campaign(strategy="TARGET_ROAS", roas=3.0))
        self._propose(
            campaigns.update_campaign_bidding,
            customer_id="111",
            campaign_id="222",
            target_roas=3.3,
        )
        op = self.campaign_service.mutate_campaigns.call_args.kwargs[
            "request"
        ].operations[0]
        self.assertAlmostEqual(op.update.target_roas.target_roas, 3.3)

    def test_bidding_first_target_has_no_percent_guard(self):
        self._set_campaign(_campaign(max_conv_cpa_micros=0))
        out = self._propose(
            campaigns.update_campaign_bidding,
            customer_id="111",
            campaign_id="222",
            target_cpa=90.0,
        )
        self.assertIn("no previous value", out["change_items"][0]["value_readable"])

    def test_bidding_rejects_non_positive(self):
        self._set_campaign(_campaign())
        with self.assertRaises(ToolError):
            campaigns.update_campaign_bidding(
                customer_id="111", campaign_id="222", target_cpa=0
            )

    def test_campaign_not_found(self):
        self.ads_service.search.return_value = iter([])
        with self.assertRaises(ToolError):
            campaigns.update_campaign_bidding(
                customer_id="111", campaign_id="222", target_cpa=120.0
            )

    def test_removed_campaign_refused(self):
        self._set_campaign(_campaign(status="REMOVED"))
        with self.assertRaises(ToolError):
            campaigns.update_campaign_bidding(
                customer_id="111", campaign_id="222", target_cpa=120.0
            )

    # ---- budget ----

    def _set_budget(self, amount_micros=20_000_000, shared=False):
        camp_row = MagicMock()
        camp_row.campaign = _campaign()
        budget_row = MagicMock()
        budget_row.campaign_budget.resource_name = (
            "customers/111/campaignBudgets/9"
        )
        budget_row.campaign_budget.amount_micros = amount_micros
        budget_row.campaign_budget.explicitly_shared = shared
        self.ads_service.search.side_effect = [
            iter([camp_row]),
            iter([budget_row]),
        ]

    def test_budget_propose(self):
        self._set_budget()
        out = self._propose(
            campaigns.update_campaign_budget,
            customer_id="111",
            campaign_id="222",
            daily_budget=25.0,
        )
        self.assertEqual(out["status"], "PROPOSED")
        self.assertIn("+25.0%", out["change_items"][0]["value_readable"])
        op = self.budget_service.mutate_campaign_budgets.call_args.kwargs[
            "request"
        ].operations[0]
        self.assertEqual(op.update.amount_micros, 25_000_000)
        self.assertEqual(list(op.update_mask.paths), ["amount_micros"])

    def test_budget_shared_refused(self):
        self._set_budget(shared=True)
        with self.assertRaises(ToolError) as ctx:
            campaigns.update_campaign_budget(
                customer_id="111", campaign_id="222", daily_budget=25.0
            )
        self.assertIn("shared", str(ctx.exception))

    def test_budget_large_change_refused(self):
        self._set_budget()
        with self.assertRaises(ToolError):
            campaigns.update_campaign_budget(
                customer_id="111", campaign_id="222", daily_budget=200.0
            )

    # ---- status ----

    def test_status_propose_and_no_remove(self):
        self._set_campaign(_campaign(status="ENABLED"))
        out = self._propose(
            campaigns.set_campaign_status,
            customer_id="111",
            campaign_id="222",
            status=campaigns.CampaignStatus.PAUSED,
        )
        item = out["change_items"][0]
        self.assertEqual(item["value_readable"], "PAUSED")
        self.assertEqual(item["original_value_readable"], "ENABLED")

    def test_status_same_status_refused(self):
        self._set_campaign(_campaign(status="PAUSED"))
        with self.assertRaises(ToolError):
            campaigns.set_campaign_status(
                customer_id="111",
                campaign_id="222",
                status=campaigns.CampaignStatus.PAUSED,
            )

    def test_status_removed_value_invalid(self):
        self._set_campaign(_campaign(status="ENABLED"))
        with self.assertRaises(ToolError):
            campaigns.set_campaign_status(
                customer_id="111", campaign_id="222", status="REMOVED"
            )

    def test_no_remove_tool_exposed(self):
        names = [
            n for n in dir(campaigns) if "remove" in n.lower() or "delete" in n.lower()
        ]
        self.assertEqual(names, [])


if __name__ == "__main__":
    unittest.main()
