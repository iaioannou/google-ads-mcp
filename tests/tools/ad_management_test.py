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

"""Test cases for the ad management tools."""

import json
import unittest
from unittest.mock import MagicMock, patch

from fastmcp.exceptions import ToolError
from google.ads.googleads.client import GoogleAdsClient
from google.auth.credentials import AnonymousCredentials

from ads_mcp.tools import ad_management as am
from ads_mcp.tools.campaign_builder import Keyword, ResponsiveSearchAd

H = ["Headline one", "Headline two", "Headline three"]
D = ["Description number one here", "Description number two here"]


class TestAdManagement(unittest.TestCase):
    """Tests with a real proto client and mocked services."""

    @classmethod
    def setUpClass(cls):
        cls.client = GoogleAdsClient(
            credentials=AnonymousCredentials(),
            developer_token="fake-token",
            use_proto_plus=True,
        )

    def setUp(self):
        self.service = MagicMock()
        self.requests = []
        self.service.mutate.side_effect = lambda request=None, **k: self.requests.append(request)
        self.rows = []
        self.service.search.side_effect = lambda **k: list(self.rows)
        for target, value in (
            ("get_googleads_client", self.client),
            ("get_googleads_service_from_client", self.service),
        ):
            p = patch.object(am.utils, target, return_value=value)
            p.start()
            self.addCleanup(p.stop)

    def _ad_group_row(self, status="ENABLED", type_="SEARCH_STANDARD"):
        row = MagicMock()
        row.ad_group.name = "AG"
        row.ad_group.status.name = status
        row.ad_group.type_.name = type_
        row.campaign.name = "Camp"
        return row

    def _ops(self):
        return list(self.requests[-1].mutate_operations)

    def test_add_keywords_propose_and_commit(self):
        self.rows = [self._ad_group_row()]
        kw = [Keyword(text="silver ring", match_type="PHRASE")]
        out = json.loads(
            am.add_keywords_to_ad_group("111", "5", kw, validate_only=True)
        )
        self.assertTrue(self.requests[-1].validate_only)
        crit = self._ops()[0].ad_group_criterion_operation.create
        self.assertEqual(crit.keyword.text, "silver ring")
        self.assertFalse(crit.negative)
        with self.assertRaises(ToolError):
            am.add_keywords_to_ad_group("111", "5", kw, validate_only=False)
        msg = am.add_keywords_to_ad_group(
            "111", "5", kw, validate_only=False, checksum=out["checksum"]
        )
        self.assertIn("Added 1", msg)
        self.assertFalse(self.requests[-1].validate_only)

    def test_negative_flag_and_validation(self):
        self.rows = [self._ad_group_row()]
        am.add_keywords_to_ad_group(
            "111", "5", [Keyword(text="free", match_type="BROAD")], negative=True
        )
        self.assertTrue(self._ops()[0].ad_group_criterion_operation.create.negative)
        with self.assertRaises(ToolError):
            am.add_keywords_to_ad_group("111", "5", [])
        with self.assertRaises(ToolError):
            am.add_keywords_to_ad_group(
                "111", "5", [Keyword(text="a", match_type="WRONG")]
            )
        with self.assertRaises(ToolError):
            am.add_keywords_to_ad_group(
                "111", "5", [Keyword(text="a"), Keyword(text="A")]
            )

    def test_ad_group_not_found_or_removed(self):
        with self.assertRaises(ToolError):
            am.add_keywords_to_ad_group("111", "5", [Keyword(text="a")])
        self.rows = [self._ad_group_row(status="REMOVED")]
        with self.assertRaises(ToolError):
            am.add_keywords_to_ad_group("111", "5", [Keyword(text="a")])

    def test_campaign_negatives(self):
        row = MagicMock()
        row.campaign.name = "Camp"
        row.campaign.status.name = "ENABLED"
        self.rows = [row]
        am.add_campaign_negative_keywords("111", "9", [Keyword(text="jobs")])
        crit = self._ops()[0].campaign_criterion_operation.create
        self.assertTrue(crit.negative)
        self.assertEqual(crit.campaign, "customers/111/campaigns/9")

    def test_create_rsa_paused_and_checks(self):
        self.rows = [self._ad_group_row()]
        ad = ResponsiveSearchAd(final_url="https://example.com", headlines=H, descriptions=D)
        am.create_responsive_search_ad("111", "5", ad)
        aga = self._ops()[0].ad_group_ad_operation.create
        self.assertEqual(aga.status.name, "PAUSED")
        self.assertEqual(len(aga.ad.responsive_search_ad.headlines), 3)
        bad = ResponsiveSearchAd(final_url="https://example.com", headlines=["a", "b"], descriptions=D)
        with self.assertRaises(ToolError):
            am.create_responsive_search_ad("111", "5", bad)
        self.rows = [self._ad_group_row(type_="DISPLAY_STANDARD")]
        with self.assertRaises(ToolError):
            am.create_responsive_search_ad("111", "5", ad)

    def test_set_ad_group_status(self):
        self.rows = [self._ad_group_row(status="ENABLED")]
        out = json.loads(am.set_ad_group_status("111", "5", "PAUSED"))
        op = self._ops()[0].ad_group_operation
        self.assertEqual(op.update.status.name, "PAUSED")
        self.assertEqual(list(op.update_mask.paths), ["status"])
        self.assertEqual(out["change_items"][0]["original_value_readable"], "ENABLED")
        with self.assertRaises(ToolError):
            am.set_ad_group_status("111", "5", "ENABLED")
        with self.assertRaises(ToolError):
            am.set_ad_group_status("111", "5", "REMOVED")

    def test_set_ad_status(self):
        row = MagicMock()
        row.ad_group_ad.status.name = "ENABLED"
        row.ad_group.name = "AG"
        self.rows = [row]
        am.set_ad_status("111", "5", "77", "PAUSED")
        op = self._ops()[0].ad_group_ad_operation
        self.assertEqual(op.update.resource_name, "customers/111/adGroupAds/5~77")
        self.rows = []
        with self.assertRaises(ToolError):
            am.set_ad_status("111", "5", "77", "PAUSED")

    def test_set_keyword_status(self):
        row = MagicMock()
        row.ad_group_criterion.status.name = "ENABLED"
        row.ad_group_criterion.keyword.text = "ring"
        row.ad_group_criterion.keyword.match_type.name = "EXACT"
        self.rows = [row]
        am.set_keyword_status("111", "5", "88", "PAUSED")
        op = self._ops()[0].ad_group_criterion_operation
        self.assertEqual(op.update.resource_name, "customers/111/adGroupCriteria/5~88")
        self.assertEqual(op.update.status.name, "PAUSED")

    def test_checksum_breaks_when_status_changes(self):
        self.rows = [self._ad_group_row(status="ENABLED")]
        out = json.loads(am.set_ad_group_status("111", "5", "PAUSED"))
        self.rows = [self._ad_group_row(status="PAUSED")]
        with self.assertRaises(ToolError):
            am.set_ad_group_status("111", "5", "ENABLED", validate_only=False, checksum=out["checksum"])

    def test_no_remove(self):
        src = open(am.__file__).read()
        self.assertNotIn(".remove", src)
        self.assertNotIn("REMOVED\"]", src)


if __name__ == "__main__":
    unittest.main()
