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

"""Tools that create complete Google Ads campaigns, one tool per campaign type.

Rules shared by every tool here:
- The campaign, its budget, ad groups / asset groups and ads are created in a
  single atomic request (all or nothing), using temporary resource IDs.
- Everything is created PAUSED. Nothing serves until a person enables it, for
  example with ``set_campaign_status``.
- Propose-and-confirm: ``validate_only=True`` (default) asks Google Ads to
  validate the whole request and returns a checksum; the commit needs the same
  parameters and that checksum.
- The daily budget is capped by ``max_daily_budget`` (default 300 in account
  currency) as a typo guard.
- Image, logo and video assets must already exist in the account (create them
  with the assets tools first); they are referenced by asset ID.
- No tool here can remove or delete anything.
"""

from typing import Any

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

from ads_mcp import propose_and_confirm as pac
import ads_mcp.utils as utils

campaign_builder_mcp = FastMCP("campaign_builder")

_MICROS = 1_000_000
_DEFAULT_MAX_DAILY_BUDGET = 300.0
_BUDGET_TEMP_ID = -1
_CAMPAIGN_TEMP_ID = -2
_FIRST_FREE_TEMP_ID = -10

# Strategy name -> kind of target it accepts.
_ALL_STRATEGIES = {
    "MAXIMIZE_CONVERSIONS",
    "MAXIMIZE_CONVERSION_VALUE",
    "TARGET_CPA",
    "TARGET_ROAS",
    "MANUAL_CPC",
    "MAXIMIZE_CLICKS",
    "TARGET_CPM",
    "MANUAL_CPV",
}

# ----------------------------------------------------------------------------
# Input models
# ----------------------------------------------------------------------------


class Keyword(BaseModel):
    """A keyword for a Search ad group."""

    text: str
    match_type: str = Field(
        default="PHRASE", description="EXACT, PHRASE or BROAD."
    )


class ResponsiveSearchAd(BaseModel):
    """A responsive search ad."""

    final_url: str
    headlines: list[str] = Field(description="3 to 15 headlines, max 30 chars.")
    descriptions: list[str] = Field(
        description="2 to 4 descriptions, max 90 chars."
    )
    path1: str | None = Field(default=None, description="Max 15 chars.")
    path2: str | None = Field(default=None, description="Max 15 chars.")


class SearchAdGroup(BaseModel):
    """A Search ad group with keywords and one responsive search ad."""

    name: str
    keywords: list[Keyword]
    ad: ResponsiveSearchAd
    cpc_bid: float | None = Field(
        default=None,
        description="Default max CPC in account currency (manual CPC only).",
    )
    negative_keywords: list[Keyword] = Field(default_factory=list)


class TextAssets(BaseModel):
    """Text assets used by Performance Max asset groups and Demand Gen ads."""

    headlines: list[str]
    descriptions: list[str]
    long_headlines: list[str] = Field(default_factory=list)
    business_name: str


class ImageAssetIds(BaseModel):
    """IDs of image assets that already exist in the account."""

    marketing_images: list[int] = Field(default_factory=list)
    square_marketing_images: list[int] = Field(default_factory=list)
    portrait_marketing_images: list[int] = Field(default_factory=list)
    logos: list[int] = Field(default_factory=list)
    landscape_logos: list[int] = Field(default_factory=list)


# ----------------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------------


class _Builder:
    """Collects MutateOperations and readable change items."""

    def __init__(self, ga_client, customer_id: str):
        self.client = ga_client
        self.cid = customer_id
        self.ops: list[Any] = []
        self.items: list[pac.ChangeItem] = []
        self._next_temp = _FIRST_FREE_TEMP_ID

    def temp_id(self) -> int:
        value = self._next_temp
        self._next_temp -= 1
        return value

    def rn(self, collection: str, temp_or_id: int | str) -> str:
        return f"customers/{self.cid}/{collection}/{temp_or_id}"

    def op(self, field: str):
        """Appends and returns a new MutateOperation with `field` selected."""
        mutate_op = self.client.get_type("MutateOperation")
        getattr(mutate_op, field)  # ensure valid
        self.ops.append((mutate_op, field))
        return mutate_op

    def finish(self) -> list[Any]:
        return [m for m, _ in self.ops]

    def note(self, entity: str, key: str, fields: dict[str, Any]):
        self.items.extend(
            pac.build_change_items("CREATE", entity, key, fields)
        )


def _enum(client, enum_name: str, value: str):
    try:
        return getattr(client.enums, enum_name)[value]
    except KeyError as exc:
        raise ToolError(f"Error: '{value}' is not a valid {enum_name}.") from exc


def _check_text_list(
    label: str,
    values: list[str],
    min_n: int,
    max_n: int,
    max_len: int,
):
    cleaned = [v.strip() for v in values if v and v.strip()]
    if not (min_n <= len(cleaned) <= max_n):
        raise ToolError(
            f"Error: {label} needs between {min_n} and {max_n} items "
            f"(got {len(cleaned)})."
        )
    for value in cleaned:
        if len(value) > max_len:
            raise ToolError(
                f"Error: {label} item exceeds {max_len} characters "
                f"({len(value)}): '{value}'."
            )
    if len({v.lower() for v in cleaned}) != len(cleaned):
        raise ToolError(f"Error: {label} contains duplicates.")
    return cleaned


def _check_url(url: str, label: str = "final_url") -> str:
    if not url or not url.lower().startswith(("http://", "https://")):
        raise ToolError(f"Error: '{label}' must start with http:// or https://.")
    return url.strip()


def _check_name(name: str) -> str:
    cleaned = (name or "").strip()
    if not cleaned or len(cleaned) > 128:
        raise ToolError("Error: 'name' must be 1 to 128 characters.")
    return cleaned


def _check_budget(daily_budget: float, max_daily_budget: float) -> int:
    if daily_budget is None or daily_budget <= 0:
        raise ToolError("Error: 'daily_budget' must be greater than zero.")
    if daily_budget > max_daily_budget:
        raise ToolError(
            f"Error: daily_budget {daily_budget:g} is above the safety limit "
            f"max_daily_budget={max_daily_budget:g}. If it is correct, repeat "
            "with a higher max_daily_budget."
        )
    return int(round(daily_budget * _MICROS))


def _check_ids(label: str, ids: list[int] | None, required: bool) -> list[int]:
    ids = list(ids or [])
    if required and not ids:
        raise ToolError(f"Error: '{label}' must not be empty.")
    if any((not isinstance(i, int)) or i <= 0 for i in ids):
        raise ToolError(f"Error: '{label}' must be positive integers.")
    return ids


def _check_assets_exist(
    ga_client, customer_id: str, ids: list[int], expected_types: set[str]
) -> None:
    """Fails if an asset ID does not exist or has the wrong asset type."""
    unique = sorted(set(ids))
    if not unique:
        return
    query = (
        "SELECT asset.id, asset.type FROM asset "
        f"WHERE asset.id IN ({', '.join(str(i) for i in unique)})"
    )
    ga_service = utils.get_googleads_service_from_client(
        ga_client, "GoogleAdsService"
    )
    found: dict[int, str] = {}
    for row in ga_service.search(customer_id=customer_id, query=query):
        found[int(row.asset.id)] = row.asset.type_.name
    for asset_id in unique:
        if asset_id not in found:
            raise ToolError(f"Error: asset {asset_id} not found in this account.")
        if found[asset_id] not in expected_types:
            raise ToolError(
                f"Error: asset {asset_id} is of type {found[asset_id]}, "
                f"expected {' or '.join(sorted(expected_types))}."
            )


def _set_bidding(
    builder: _Builder,
    campaign,
    strategy: str,
    allowed: set[str],
    target_cpa: float | None,
    target_roas: float | None,
) -> str:
    """Sets the campaign bidding strategy; returns a readable description."""
    client = builder.client
    if strategy not in _ALL_STRATEGIES:
        raise ToolError(
            f"Error: unknown bidding_strategy '{strategy}'. "
            f"Use one of {sorted(_ALL_STRATEGIES)}."
        )
    if strategy not in allowed:
        raise ToolError(
            f"Error: bidding_strategy '{strategy}' is not available for this "
            f"campaign type. Allowed: {sorted(allowed)}."
        )
    cpa_ok = strategy in ("TARGET_CPA", "MAXIMIZE_CONVERSIONS")
    roas_ok = strategy in ("TARGET_ROAS", "MAXIMIZE_CONVERSION_VALUE")
    if target_cpa is not None and not cpa_ok:
        raise ToolError("Error: 'target_cpa' does not apply to this strategy.")
    if target_roas is not None and not roas_ok:
        raise ToolError("Error: 'target_roas' does not apply to this strategy.")
    if target_cpa is not None and target_cpa <= 0:
        raise ToolError("Error: 'target_cpa' must be greater than zero.")
    if target_roas is not None and target_roas <= 0:
        raise ToolError("Error: 'target_roas' must be greater than zero.")
    if strategy == "TARGET_CPA" and target_cpa is None:
        raise ToolError("Error: TARGET_CPA needs 'target_cpa'.")
    if strategy == "TARGET_ROAS" and target_roas is None:
        raise ToolError("Error: TARGET_ROAS needs 'target_roas'.")

    desc = strategy
    if strategy == "MAXIMIZE_CONVERSIONS":
        client.copy_from(
            campaign.maximize_conversions, client.get_type("MaximizeConversions")
        )
        if target_cpa is not None:
            campaign.maximize_conversions.target_cpa_micros = int(
                round(target_cpa * _MICROS)
            )
            desc += f" (target CPA {target_cpa:g})"
    elif strategy == "TARGET_CPA":
        campaign.target_cpa.target_cpa_micros = int(round(target_cpa * _MICROS))
        desc += f" (target CPA {target_cpa:g})"
    elif strategy == "MAXIMIZE_CONVERSION_VALUE":
        client.copy_from(
            campaign.maximize_conversion_value,
            client.get_type("MaximizeConversionValue"),
        )
        if target_roas is not None:
            campaign.maximize_conversion_value.target_roas = float(target_roas)
            desc += f" (target ROAS {target_roas:g})"
    elif strategy == "TARGET_ROAS":
        campaign.target_roas.target_roas = float(target_roas)
        desc += f" (target ROAS {target_roas:g})"
    elif strategy == "MANUAL_CPC":
        campaign.manual_cpc.enhanced_cpc_enabled = False
    elif strategy == "MAXIMIZE_CLICKS":
        client.copy_from(campaign.target_spend, client.get_type("TargetSpend"))
    elif strategy == "TARGET_CPM":
        client.copy_from(campaign.target_cpm, client.get_type("TargetCpm"))
    elif strategy == "MANUAL_CPV":
        client.copy_from(campaign.manual_cpv, client.get_type("ManualCpv"))
    return desc


def _add_budget_and_campaign(
    builder: _Builder,
    *,
    name: str,
    channel_type: str,
    daily_budget_micros: int,
    strategy: str,
    allowed_strategies: set[str],
    target_cpa: float | None,
    target_roas: float | None,
    start_date: str | None,
    end_date: str | None,
    tracking_url_template: str | None = None,
):
    """Adds the budget and campaign operations; returns the campaign message."""
    client = builder.client

    budget_op = builder.op("campaign_budget_operation").campaign_budget_operation
    budget = budget_op.create
    budget.resource_name = builder.rn("campaignBudgets", _BUDGET_TEMP_ID)
    budget.name = f"{name} budget"
    budget.amount_micros = daily_budget_micros
    budget.delivery_method = client.enums.BudgetDeliveryMethodEnum.STANDARD
    budget.explicitly_shared = False

    camp_op = builder.op("campaign_operation").campaign_operation
    campaign = camp_op.create
    campaign.resource_name = builder.rn("campaigns", _CAMPAIGN_TEMP_ID)
    campaign.name = name
    campaign.status = client.enums.CampaignStatusEnum.PAUSED
    campaign.advertising_channel_type = _enum(
        client, "AdvertisingChannelTypeEnum", channel_type
    )
    campaign.campaign_budget = budget.resource_name
    campaign.contains_eu_political_advertising = (
        client.enums.EuPoliticalAdvertisingStatusEnum.DOES_NOT_CONTAIN_EU_POLITICAL_ADVERTISING
    )
    bidding_desc = _set_bidding(
        builder, campaign, strategy, allowed_strategies, target_cpa, target_roas
    )
    if start_date:
        campaign.start_date_time = f"{start_date} 00:00:00"
    if end_date:
        campaign.end_date_time = f"{end_date} 23:59:59"
    if tracking_url_template:
        campaign.tracking_url_template = tracking_url_template

    builder.note(
        f"Campaign ({channel_type})",
        name,
        {
            "name": name,
            "status": "PAUSED",
            "daily budget": f"{daily_budget_micros / _MICROS:g}",
            "bidding": bidding_desc,
            "start date": start_date,
            "end date": end_date,
            "EU political advertising": "does not contain",
        },
    )
    return campaign


def _add_targeting(
    builder: _Builder,
    geo_target_ids: list[int],
    language_ids: list[int],
    negative_keywords: list[Keyword] | None = None,
):
    client = builder.client
    campaign_rn = builder.rn("campaigns", _CAMPAIGN_TEMP_ID)
    for geo_id in geo_target_ids:
        crit = builder.op("campaign_criterion_operation").campaign_criterion_operation.create
        crit.campaign = campaign_rn
        crit.location.geo_target_constant = f"geoTargetConstants/{geo_id}"
    for lang_id in language_ids:
        crit = builder.op("campaign_criterion_operation").campaign_criterion_operation.create
        crit.campaign = campaign_rn
        crit.language.language_constant = f"languageConstants/{lang_id}"
    for neg in negative_keywords or []:
        crit = builder.op("campaign_criterion_operation").campaign_criterion_operation.create
        crit.campaign = campaign_rn
        crit.negative = True
        crit.keyword.text = neg.text.strip()
        crit.keyword.match_type = _enum(client, "KeywordMatchTypeEnum", neg.match_type)
    builder.note(
        "Campaign targeting",
        "location and language",
        {
            "location IDs": geo_target_ids or None,
            "language IDs": language_ids or None,
            "campaign negative keywords": (
                [f"{n.text} [{n.match_type}]" for n in negative_keywords]
                if negative_keywords
                else None
            ),
        },
    )


def _add_text_asset(builder: _Builder, text: str) -> str:
    asset_op = builder.op("asset_operation").asset_operation.create
    temp = builder.temp_id()
    asset_op.resource_name = builder.rn("assets", temp)
    asset_op.text_asset.text = text
    return asset_op.resource_name


def _ad_text(client, text: str):
    asset = client.get_type("AdTextAsset")
    asset.text = text
    return asset


def _ad_image(client, builder: _Builder, asset_id: int):
    img = client.get_type("AdImageAsset")
    img.asset = builder.rn("assets", asset_id)
    return img


def _ad_video(client, builder: _Builder, asset_id: int):
    vid = client.get_type("AdVideoAsset")
    vid.asset = builder.rn("assets", asset_id)
    return vid


def _add_ad_group(
    builder: _Builder,
    name: str,
    ad_group_type: str | None,
    cpc_bid: float | None = None,
) -> str:
    client = builder.client
    ag = builder.op("ad_group_operation").ad_group_operation.create
    temp = builder.temp_id()
    ag.resource_name = builder.rn("adGroups", temp)
    ag.name = name
    ag.campaign = builder.rn("campaigns", _CAMPAIGN_TEMP_ID)
    ag.status = client.enums.AdGroupStatusEnum.PAUSED
    if ad_group_type:
        ag.type_ = _enum(client, "AdGroupTypeEnum", ad_group_type)
    if cpc_bid is not None:
        if cpc_bid <= 0:
            raise ToolError("Error: 'cpc_bid' must be greater than zero.")
        ag.cpc_bid_micros = int(round(cpc_bid * _MICROS))
    builder.note(
        "Ad group",
        name,
        {"name": name, "status": "PAUSED", "type": ad_group_type, "max CPC": cpc_bid},
    )
    return ag.resource_name


def _new_ad(builder: _Builder, ad_group_rn: str, final_url: str):
    client = builder.client
    aga = builder.op("ad_group_ad_operation").ad_group_ad_operation.create
    aga.ad_group = ad_group_rn
    aga.status = client.enums.AdGroupAdStatusEnum.PAUSED
    aga.ad.final_urls.append(final_url)
    return aga.ad


def _finish(
    *,
    builder: _Builder,
    customer_id: str,
    ga_client,
    campaign_name: str,
    validate_only: bool,
    checksum: str | None,
) -> str:
    operations = builder.finish()
    ga_service = utils.get_googleads_service_from_client(
        ga_client, "GoogleAdsService"
    )

    def _validate():
        request = ga_client.get_type("MutateGoogleAdsRequest")
        request.customer_id = customer_id
        request.validate_only = True
        request.partial_failure = False
        request.mutate_operations.extend(operations)
        ga_service.mutate(request=request)

    def _commit() -> str:
        request = ga_client.get_type("MutateGoogleAdsRequest")
        request.customer_id = customer_id
        request.validate_only = False
        request.partial_failure = False
        request.mutate_operations.extend(operations)
        response = ga_service.mutate(request=request)
        created = []
        for item in response.mutate_operation_responses:
            for kind in (
                "campaign_result",
                "campaign_budget_result",
                "ad_group_result",
                "asset_group_result",
            ):
                result = getattr(item, kind, None)
                name = getattr(result, "resource_name", "") if result else ""
                if name:
                    created.append(name)
        return (
            f"Created campaign '{campaign_name}' (PAUSED). Resources: "
            + ", ".join(created)
            + ". Nothing is serving; enable it with set_campaign_status "
            "after reviewing it in Google Ads."
        )

    return pac.propose_and_confirm(
        customer_id=customer_id,
        validate_only=validate_only,
        checksum=checksum,
        operation_payload={"operations": operations},
        change_items=builder.items,
        validate_fn=_validate,
        commit_fn=_commit,
        error_prefix="Failed to create campaign",
    )


def _prepare(customer_id, login_customer_id):
    cid = utils.clean_customer_id(customer_id)
    if not cid:
        raise ToolError("Error: 'customer_id' must contain digits.")
    ga_client = utils.get_googleads_client(login_customer_id=login_customer_id)
    return cid, ga_client


_ANN = ToolAnnotations(readOnlyHint=False, destructiveHint=False)


# ----------------------------------------------------------------------------
# Search
# ----------------------------------------------------------------------------


@campaign_builder_mcp.tool(annotations=_ANN)
def create_search_campaign(
    customer_id: str | int,
    name: str,
    daily_budget: float,
    ad_groups: list[SearchAdGroup],
    geo_target_ids: list[int],
    language_ids: list[int],
    bidding_strategy: str = "MAXIMIZE_CONVERSIONS",
    target_cpa: float | None = None,
    target_roas: float | None = None,
    campaign_negative_keywords: list[Keyword] | None = None,
    include_search_partners: bool = False,
    include_display_network: bool = False,
    start_date: str | None = None,
    end_date: str | None = None,
    max_daily_budget: float = _DEFAULT_MAX_DAILY_BUDGET,
    login_customer_id: str | int | None = None,
    validate_only: bool = True,
    checksum: str | None = None,
) -> str:
    """Creates a Search campaign with ad groups, keywords and responsive search ads.

    Creates the campaign PAUSED, in one atomic request (all or nothing).

    Propose & Confirm Workflow (`validate_only` and `checksum`):
    1. Call with `validate_only=True` (the default). Google Ads validates the whole request; the tool returns `change_items` and a `checksum` without creating anything.
    2. Present the `change_items` to the user and wait for explicit approval.
    3. Only after confirmation, call again with `validate_only=False`, the exact same parameters and the returned `checksum`.
    Args:
        customer_id: Google Ads Customer ID.
        name: Campaign name.
        daily_budget: Daily budget in account currency (for example 20 for 20 euros).
        ad_groups: Ad groups, each with keywords and one responsive search ad.
        geo_target_ids: Location IDs (geoTargetConstants), for example 2196 for Cyprus.
        language_ids: Language IDs (languageConstants), for example 1000 for English, 1022 for Greek.
        bidding_strategy: MAXIMIZE_CONVERSIONS (default), MAXIMIZE_CONVERSION_VALUE, TARGET_CPA, TARGET_ROAS, MANUAL_CPC or MAXIMIZE_CLICKS.
        target_cpa: Target CPA in account currency (TARGET_CPA, or optional for MAXIMIZE_CONVERSIONS).
        target_roas: Target ROAS ratio (TARGET_ROAS, or optional for MAXIMIZE_CONVERSION_VALUE).
        campaign_negative_keywords: Optional campaign-level negative keywords.
        include_search_partners: Serve on Search partners. Default False.
        include_display_network: Serve on the Display Network (Search campaigns default to off). Default False.
        start_date: Optional start date YYYY-MM-DD.
        end_date: Optional end date YYYY-MM-DD.
        max_daily_budget: Typo guard; budgets above this are refused. Default 300.
        login_customer_id: Optional manager customer ID.
        validate_only: If True (default), validates and proposes only.
        checksum: Required when `validate_only=False`.
    """
    cid, ga_client = _prepare(customer_id, login_customer_id)
    name = _check_name(name)
    budget_micros = _check_budget(daily_budget, max_daily_budget)
    geo = _check_ids("geo_target_ids", geo_target_ids, True)
    langs = _check_ids("language_ids", language_ids, True)
    if not ad_groups:
        raise ToolError("Error: at least one ad group is required.")

    builder = _Builder(ga_client, cid)
    campaign = _add_budget_and_campaign(
        builder,
        name=name,
        channel_type="SEARCH",
        daily_budget_micros=budget_micros,
        strategy=bidding_strategy,
        allowed_strategies={
            "MAXIMIZE_CONVERSIONS",
            "MAXIMIZE_CONVERSION_VALUE",
            "TARGET_CPA",
            "TARGET_ROAS",
            "MANUAL_CPC",
            "MAXIMIZE_CLICKS",
        },
        target_cpa=target_cpa,
        target_roas=target_roas,
        start_date=start_date,
        end_date=end_date,
    )
    campaign.network_settings.target_google_search = True
    campaign.network_settings.target_search_network = include_search_partners
    campaign.network_settings.target_content_network = include_display_network
    _add_targeting(builder, geo, langs, campaign_negative_keywords)

    for group in ad_groups:
        gname = _check_name(group.name)
        if not group.keywords:
            raise ToolError(f"Error: ad group '{gname}' needs keywords.")
        ad = group.ad
        headlines = _check_text_list("headlines", ad.headlines, 3, 15, 30)
        descriptions = _check_text_list("descriptions", ad.descriptions, 2, 4, 90)
        url = _check_url(ad.final_url)
        for path in (ad.path1, ad.path2):
            if path and len(path) > 15:
                raise ToolError("Error: path1/path2 must be at most 15 characters.")
        ag_rn = _add_ad_group(
            builder,
            gname,
            "SEARCH_STANDARD",
            group.cpc_bid if bidding_strategy == "MANUAL_CPC" else None,
        )
        for kw in group.keywords:
            crit = builder.op("ad_group_criterion_operation").ad_group_criterion_operation.create
            crit.ad_group = ag_rn
            crit.status = ga_client.enums.AdGroupCriterionStatusEnum.ENABLED
            crit.keyword.text = kw.text.strip()
            crit.keyword.match_type = _enum(ga_client, "KeywordMatchTypeEnum", kw.match_type)
        for neg in group.negative_keywords:
            crit = builder.op("ad_group_criterion_operation").ad_group_criterion_operation.create
            crit.ad_group = ag_rn
            crit.negative = True
            crit.keyword.text = neg.text.strip()
            crit.keyword.match_type = _enum(ga_client, "KeywordMatchTypeEnum", neg.match_type)
        new_ad = _new_ad(builder, ag_rn, url)
        for h in headlines:
            new_ad.responsive_search_ad.headlines.append(_ad_text(ga_client, h))
        for d in descriptions:
            new_ad.responsive_search_ad.descriptions.append(_ad_text(ga_client, d))
        if ad.path1:
            new_ad.responsive_search_ad.path1 = ad.path1
        if ad.path2:
            new_ad.responsive_search_ad.path2 = ad.path2
        builder.note(
            "Keywords and responsive search ad",
            gname,
            {
                "keywords": [f"{k.text} [{k.match_type}]" for k in group.keywords],
                "ad group negative keywords": [
                    f"{k.text} [{k.match_type}]" for k in group.negative_keywords
                ]
                or None,
                "final URL": url,
                "headlines": headlines,
                "descriptions": descriptions,
                "paths": "/".join(p for p in (ad.path1, ad.path2) if p) or None,
            },
        )

    return _finish(
        builder=builder,
        customer_id=cid,
        ga_client=ga_client,
        campaign_name=name,
        validate_only=validate_only,
        checksum=checksum,
    )


# ----------------------------------------------------------------------------
# Performance Max
# ----------------------------------------------------------------------------


@campaign_builder_mcp.tool(annotations=_ANN)
def create_performance_max_campaign(
    customer_id: str | int,
    name: str,
    daily_budget: float,
    asset_group_name: str,
    final_url: str,
    text: TextAssets,
    images: ImageAssetIds,
    geo_target_ids: list[int],
    language_ids: list[int],
    bidding_strategy: str = "MAXIMIZE_CONVERSION_VALUE",
    target_cpa: float | None = None,
    target_roas: float | None = None,
    search_themes: list[str] | None = None,
    video_asset_ids: list[int] | None = None,
    merchant_id: int | None = None,
    feed_label: str | None = None,
    url_expansion_opt_out: bool = False,
    path1: str | None = None,
    path2: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    max_daily_budget: float = _DEFAULT_MAX_DAILY_BUDGET,
    login_customer_id: str | int | None = None,
    validate_only: bool = True,
    checksum: str | None = None,
) -> str:
    """Creates a Performance Max campaign with one asset group (optionally retail with a Merchant Center feed).

    Creates the campaign PAUSED, in one atomic request (all or nothing).

    Propose & Confirm Workflow (`validate_only` and `checksum`):
    1. Call with `validate_only=True` (the default). Google Ads validates the whole request; the tool returns `change_items` and a `checksum` without creating anything.
    2. Present the `change_items` to the user and wait for explicit approval.
    3. Only after confirmation, call again with `validate_only=False`, the exact same parameters and the returned `checksum`.
    Image, logo and video assets must already exist in the account; pass their asset IDs.

    Args:
        customer_id: Google Ads Customer ID.
        name: Campaign name.
        daily_budget: Daily budget in account currency.
        asset_group_name: Name of the single asset group.
        final_url: Landing page URL.
        text: headlines (3-15, max 30 chars), long_headlines (1-5, max 90), descriptions (2-5, max 90, at least one of max 60) and business_name (max 25).
        images: asset IDs. Needs at least 1 marketing image (1.91:1), 1 square image (1:1) and 1 logo (1:1).
        geo_target_ids: Location IDs.
        language_ids: Language IDs.
        bidding_strategy: MAXIMIZE_CONVERSION_VALUE (default; optional target_roas) or MAXIMIZE_CONVERSIONS (optional target_cpa), or TARGET_ROAS / TARGET_CPA.
        target_cpa: Optional target CPA.
        target_roas: Optional target ROAS ratio.
        search_themes: Optional search themes (audience signal), up to 25.
        video_asset_ids: Optional YouTube video asset IDs.
        merchant_id: Merchant Center ID, only for a retail (product feed) campaign.
        feed_label: Optional feed label for retail campaigns.
        url_expansion_opt_out: True to turn off final URL expansion. Default False.
        path1: Optional display path, max 15 chars.
        path2: Optional display path, max 15 chars.
        start_date: Optional start date YYYY-MM-DD.
        end_date: Optional end date YYYY-MM-DD.
        max_daily_budget: Typo guard. Default 300.
        login_customer_id: Optional manager customer ID.
        validate_only: If True (default), validates and proposes only.
        checksum: Required when `validate_only=False`.
    """
    cid, ga_client = _prepare(customer_id, login_customer_id)
    name = _check_name(name)
    ag_name = _check_name(asset_group_name)
    url = _check_url(final_url)
    budget_micros = _check_budget(daily_budget, max_daily_budget)
    geo = _check_ids("geo_target_ids", geo_target_ids, True)
    langs = _check_ids("language_ids", language_ids, True)

    headlines = _check_text_list("headlines", text.headlines, 3, 15, 30)
    long_headlines = _check_text_list("long_headlines", text.long_headlines, 1, 5, 90)
    descriptions = _check_text_list("descriptions", text.descriptions, 2, 5, 90)
    if not any(len(d) <= 60 for d in descriptions):
        raise ToolError("Error: at least one description must be 60 characters or fewer.")
    business_name = _check_text_list("business_name", [text.business_name], 1, 1, 25)[0]
    for path in (path1, path2):
        if path and len(path) > 15:
            raise ToolError("Error: path1/path2 must be at most 15 characters.")
    themes = _check_text_list("search_themes", search_themes or [], 0, 25, 80)

    marketing = _check_ids("marketing_images", images.marketing_images, True)
    square = _check_ids("square_marketing_images", images.square_marketing_images, True)
    portrait = _check_ids("portrait_marketing_images", images.portrait_marketing_images, False)
    logos = _check_ids("logos", images.logos, True)
    landscape_logos = _check_ids("landscape_logos", images.landscape_logos, False)
    videos = _check_ids("video_asset_ids", video_asset_ids, False)
    if len(marketing) > 20 or len(square) > 20 or len(logos) > 5:
        raise ToolError("Error: too many images (max 20 marketing, 20 square, 5 logos).")
    _check_assets_exist(
        ga_client, cid, marketing + square + portrait + logos + landscape_logos, {"IMAGE"}
    )
    _check_assets_exist(ga_client, cid, videos, {"YOUTUBE_VIDEO"})

    builder = _Builder(ga_client, cid)
    campaign = _add_budget_and_campaign(
        builder,
        name=name,
        channel_type="PERFORMANCE_MAX",
        daily_budget_micros=budget_micros,
        strategy=bidding_strategy,
        allowed_strategies={
            "MAXIMIZE_CONVERSIONS",
            "MAXIMIZE_CONVERSION_VALUE",
            "TARGET_CPA",
            "TARGET_ROAS",
        },
        target_cpa=target_cpa,
        target_roas=target_roas,
        start_date=start_date,
        end_date=end_date,
    )
    if url_expansion_opt_out:
        setting = type(campaign).pb(campaign).asset_automation_settings.add()
        setting.asset_automation_type = (
            ga_client.enums.AssetAutomationTypeEnum.FINAL_URL_EXPANSION_TEXT_ASSET_AUTOMATION
        )
        setting.asset_automation_status = (
            ga_client.enums.AssetAutomationStatusEnum.OPTED_OUT
        )
    if merchant_id:
        campaign.shopping_setting.merchant_id = int(merchant_id)
        if feed_label:
            campaign.shopping_setting.feed_label = feed_label
    _add_targeting(builder, geo, langs)

    ag = builder.op("asset_group_operation").asset_group_operation.create
    ag_temp = builder.temp_id()
    ag.resource_name = builder.rn("assetGroups", ag_temp)
    ag.campaign = builder.rn("campaigns", _CAMPAIGN_TEMP_ID)
    ag.name = ag_name
    ag.status = ga_client.enums.AssetGroupStatusEnum.PAUSED
    ag.final_urls.append(url)
    if path1:
        ag.path1 = path1
    if path2:
        ag.path2 = path2
    ag_rn = ag.resource_name

    def link(asset_rn: str, field_type: str):
        link_op = builder.op("asset_group_asset_operation").asset_group_asset_operation.create
        link_op.asset_group = ag_rn
        link_op.asset = asset_rn
        link_op.field_type = _enum(ga_client, "AssetFieldTypeEnum", field_type)

    for text_list, field in (
        (headlines, "HEADLINE"),
        (long_headlines, "LONG_HEADLINE"),
        (descriptions, "DESCRIPTION"),
        ([business_name], "BUSINESS_NAME"),
    ):
        for value in text_list:
            link(_add_text_asset(builder, value), field)
    for ids, field in (
        (marketing, "MARKETING_IMAGE"),
        (square, "SQUARE_MARKETING_IMAGE"),
        (portrait, "PORTRAIT_MARKETING_IMAGE"),
        (logos, "LOGO"),
        (landscape_logos, "LANDSCAPE_LOGO"),
        (videos, "YOUTUBE_VIDEO"),
    ):
        for asset_id in ids:
            link(builder.rn("assets", asset_id), field)

    for theme in themes:
        sig = builder.op("asset_group_signal_operation").asset_group_signal_operation.create
        sig.asset_group = ag_rn
        sig.search_theme.text = theme

    builder.note(
        "Asset group",
        ag_name,
        {
            "name": ag_name,
            "status": "PAUSED",
            "final URL": url,
            "headlines": headlines,
            "long headlines": long_headlines,
            "descriptions": descriptions,
            "business name": business_name,
            "marketing image IDs": marketing,
            "square image IDs": square,
            "portrait image IDs": portrait or None,
            "logo IDs": logos,
            "landscape logo IDs": landscape_logos or None,
            "video IDs": videos or None,
            "search themes": themes or None,
            "Merchant Center ID": merchant_id,
            "final URL expansion": "off" if url_expansion_opt_out else "on",
        },
    )

    return _finish(
        builder=builder,
        customer_id=cid,
        ga_client=ga_client,
        campaign_name=name,
        validate_only=validate_only,
        checksum=checksum,
    )


# ----------------------------------------------------------------------------
# Demand Gen
# ----------------------------------------------------------------------------


@campaign_builder_mcp.tool(annotations=_ANN)
def create_demand_gen_campaign(
    customer_id: str | int,
    name: str,
    daily_budget: float,
    ad_group_name: str,
    final_url: str,
    text: TextAssets,
    images: ImageAssetIds,
    geo_target_ids: list[int],
    language_ids: list[int],
    bidding_strategy: str = "MAXIMIZE_CONVERSIONS",
    target_cpa: float | None = None,
    target_roas: float | None = None,
    call_to_action: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    max_daily_budget: float = _DEFAULT_MAX_DAILY_BUDGET,
    login_customer_id: str | int | None = None,
    validate_only: bool = True,
    checksum: str | None = None,
) -> str:
    """Creates a Demand Gen campaign with one ad group and one multi-asset (image) ad.

    Creates the campaign PAUSED, in one atomic request (all or nothing).

    Propose & Confirm Workflow (`validate_only` and `checksum`):
    1. Call with `validate_only=True` (the default). Google Ads validates the whole request; the tool returns `change_items` and a `checksum` without creating anything.
    2. Present the `change_items` to the user and wait for explicit approval.
    3. Only after confirmation, call again with `validate_only=False`, the exact same parameters and the returned `checksum`.
    Image and logo assets must already exist in the account. Audiences, channel controls and video ads are not set by this tool; add them in Google Ads before enabling.

    Args:
        customer_id: Google Ads Customer ID.
        name: Campaign name.
        daily_budget: Daily budget in account currency.
        ad_group_name: Ad group name.
        final_url: Landing page URL.
        text: headlines (1-5, max 40 chars), descriptions (1-5, max 90) and business_name (max 25). long_headlines is ignored.
        images: asset IDs; needs at least one marketing image (1.91:1) or square image (1:1), plus one logo (1:1).
        geo_target_ids: Location IDs.
        language_ids: Language IDs.
        bidding_strategy: MAXIMIZE_CONVERSIONS (default; optional target_cpa), MAXIMIZE_CONVERSION_VALUE, TARGET_CPA, TARGET_ROAS or MAXIMIZE_CLICKS.
        target_cpa: Optional target CPA.
        target_roas: Optional target ROAS ratio.
        call_to_action: Optional text such as LEARN_MORE, SHOP_NOW, SIGN_UP, BOOK_NOW, GET_QUOTE, CONTACT_US.
        start_date: Optional start date YYYY-MM-DD.
        end_date: Optional end date YYYY-MM-DD.
        max_daily_budget: Typo guard. Default 300.
        login_customer_id: Optional manager customer ID.
        validate_only: If True (default), validates and proposes only.
        checksum: Required when `validate_only=False`.
    """
    cid, ga_client = _prepare(customer_id, login_customer_id)
    name = _check_name(name)
    ag_name = _check_name(ad_group_name)
    url = _check_url(final_url)
    budget_micros = _check_budget(daily_budget, max_daily_budget)
    geo = _check_ids("geo_target_ids", geo_target_ids, True)
    langs = _check_ids("language_ids", language_ids, True)
    headlines = _check_text_list("headlines", text.headlines, 1, 5, 40)
    descriptions = _check_text_list("descriptions", text.descriptions, 1, 5, 90)
    business_name = _check_text_list("business_name", [text.business_name], 1, 1, 25)[0]
    marketing = _check_ids("marketing_images", images.marketing_images, False)
    square = _check_ids("square_marketing_images", images.square_marketing_images, False)
    portrait = _check_ids("portrait_marketing_images", images.portrait_marketing_images, False)
    logos = _check_ids("logos", images.logos, True)
    if not (marketing or square):
        raise ToolError("Error: provide at least one marketing image or square image.")
    _check_assets_exist(ga_client, cid, marketing + square + portrait + logos, {"IMAGE"})
    cta = call_to_action.strip().replace(" ", "_").upper() if call_to_action else None
    if cta:
        _enum(ga_client, "CallToActionTypeEnum", cta)

    builder = _Builder(ga_client, cid)
    campaign = _add_budget_and_campaign(
        builder,
        name=name,
        channel_type="DEMAND_GEN",
        daily_budget_micros=budget_micros,
        strategy=bidding_strategy,
        allowed_strategies={
            "MAXIMIZE_CONVERSIONS",
            "MAXIMIZE_CONVERSION_VALUE",
            "TARGET_CPA",
            "TARGET_ROAS",
            "MAXIMIZE_CLICKS",
        },
        target_cpa=target_cpa,
        target_roas=target_roas,
        start_date=start_date,
        end_date=end_date,
    )
    del campaign
    _add_targeting(builder, geo, langs)

    ag_rn = _add_ad_group(builder, ag_name, None)
    ad = _new_ad(builder, ag_rn, url)
    ad.name = f"{name} ad"
    multi = ad.demand_gen_multi_asset_ad
    for h in headlines:
        multi.headlines.append(_ad_text(ga_client, h))
    for d in descriptions:
        multi.descriptions.append(_ad_text(ga_client, d))
    multi.business_name = business_name
    for asset_id in marketing:
        multi.marketing_images.append(_ad_image(ga_client, builder, asset_id))
    for asset_id in square:
        multi.square_marketing_images.append(_ad_image(ga_client, builder, asset_id))
    for asset_id in portrait:
        multi.portrait_marketing_images.append(_ad_image(ga_client, builder, asset_id))
    for asset_id in logos:
        multi.logo_images.append(_ad_image(ga_client, builder, asset_id))
    if cta:
        multi.call_to_action_text = cta

    builder.note(
        "Demand Gen multi-asset ad",
        ag_name,
        {
            "final URL": url,
            "headlines": headlines,
            "descriptions": descriptions,
            "business name": business_name,
            "marketing image IDs": marketing or None,
            "square image IDs": square or None,
            "portrait image IDs": portrait or None,
            "logo IDs": logos,
            "call to action": cta,
        },
    )
    return _finish(
        builder=builder,
        customer_id=cid,
        ga_client=ga_client,
        campaign_name=name,
        validate_only=validate_only,
        checksum=checksum,
    )


# ----------------------------------------------------------------------------
# Display
# ----------------------------------------------------------------------------


@campaign_builder_mcp.tool(annotations=_ANN)
def create_display_campaign(
    customer_id: str | int,
    name: str,
    daily_budget: float,
    ad_group_name: str,
    final_url: str,
    text: TextAssets,
    images: ImageAssetIds,
    geo_target_ids: list[int],
    language_ids: list[int],
    bidding_strategy: str = "MAXIMIZE_CONVERSIONS",
    target_cpa: float | None = None,
    target_roas: float | None = None,
    call_to_action: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    max_daily_budget: float = _DEFAULT_MAX_DAILY_BUDGET,
    login_customer_id: str | int | None = None,
    validate_only: bool = True,
    checksum: str | None = None,
) -> str:
    """Creates a Display campaign with one ad group and one responsive display ad.

    Creates the campaign PAUSED, in one atomic request (all or nothing).

    Propose & Confirm Workflow (`validate_only` and `checksum`):
    1. Call with `validate_only=True` (the default). Google Ads validates the whole request; the tool returns `change_items` and a `checksum` without creating anything.
    2. Present the `change_items` to the user and wait for explicit approval.
    3. Only after confirmation, call again with `validate_only=False`, the exact same parameters and the returned `checksum`.
    Image and logo assets must already exist in the account. Targeting beyond location and language (audiences, topics, placements) is not set by this tool.

    Args:
        customer_id: Google Ads Customer ID.
        name: Campaign name.
        daily_budget: Daily budget in account currency.
        ad_group_name: Ad group name.
        final_url: Landing page URL.
        text: headlines (1-5, max 30), long_headlines (exactly 1, max 90), descriptions (1-5, max 90), business_name (max 25).
        images: asset IDs; needs at least 1 marketing image (1.91:1), 1 square image (1:1) and 1 logo (1:1).
        geo_target_ids: Location IDs.
        language_ids: Language IDs.
        bidding_strategy: MAXIMIZE_CONVERSIONS (default), MAXIMIZE_CONVERSION_VALUE, TARGET_CPA, TARGET_ROAS, MANUAL_CPC or MAXIMIZE_CLICKS.
        target_cpa: Optional target CPA.
        target_roas: Optional target ROAS ratio.
        call_to_action: Optional text such as LEARN_MORE or SHOP_NOW.
        start_date: Optional start date YYYY-MM-DD.
        end_date: Optional end date YYYY-MM-DD.
        max_daily_budget: Typo guard. Default 300.
        login_customer_id: Optional manager customer ID.
        validate_only: If True (default), validates and proposes only.
        checksum: Required when `validate_only=False`.
    """
    cid, ga_client = _prepare(customer_id, login_customer_id)
    name = _check_name(name)
    ag_name = _check_name(ad_group_name)
    url = _check_url(final_url)
    budget_micros = _check_budget(daily_budget, max_daily_budget)
    geo = _check_ids("geo_target_ids", geo_target_ids, True)
    langs = _check_ids("language_ids", language_ids, True)
    headlines = _check_text_list("headlines", text.headlines, 1, 5, 30)
    long_headline = _check_text_list("long_headlines", text.long_headlines, 1, 1, 90)[0]
    descriptions = _check_text_list("descriptions", text.descriptions, 1, 5, 90)
    business_name = _check_text_list("business_name", [text.business_name], 1, 1, 25)[0]
    marketing = _check_ids("marketing_images", images.marketing_images, True)
    square = _check_ids("square_marketing_images", images.square_marketing_images, True)
    logos = _check_ids("logos", images.logos, True)
    _check_assets_exist(ga_client, cid, marketing + square + logos, {"IMAGE"})
    cta = call_to_action.strip() if call_to_action else None

    builder = _Builder(ga_client, cid)
    campaign = _add_budget_and_campaign(
        builder,
        name=name,
        channel_type="DISPLAY",
        daily_budget_micros=budget_micros,
        strategy=bidding_strategy,
        allowed_strategies={
            "MAXIMIZE_CONVERSIONS",
            "MAXIMIZE_CONVERSION_VALUE",
            "TARGET_CPA",
            "TARGET_ROAS",
            "MANUAL_CPC",
            "MAXIMIZE_CLICKS",
        },
        target_cpa=target_cpa,
        target_roas=target_roas,
        start_date=start_date,
        end_date=end_date,
    )
    campaign.network_settings.target_content_network = True
    _add_targeting(builder, geo, langs)

    ag_rn = _add_ad_group(builder, ag_name, "DISPLAY_STANDARD")
    ad = _new_ad(builder, ag_rn, url)
    rda = ad.responsive_display_ad
    for h in headlines:
        rda.headlines.append(_ad_text(ga_client, h))
    rda.long_headline.text = long_headline
    for d in descriptions:
        rda.descriptions.append(_ad_text(ga_client, d))
    rda.business_name = business_name
    for asset_id in marketing:
        rda.marketing_images.append(_ad_image(ga_client, builder, asset_id))
    for asset_id in square:
        rda.square_marketing_images.append(_ad_image(ga_client, builder, asset_id))
    for asset_id in logos:
        rda.logo_images.append(_ad_image(ga_client, builder, asset_id))
    if cta:
        rda.call_to_action_text = cta

    builder.note(
        "Responsive display ad",
        ag_name,
        {
            "final URL": url,
            "headlines": headlines,
            "long headline": long_headline,
            "descriptions": descriptions,
            "business name": business_name,
            "marketing image IDs": marketing,
            "square image IDs": square,
            "logo IDs": logos,
            "call to action": cta,
        },
    )
    return _finish(
        builder=builder,
        customer_id=cid,
        ga_client=ga_client,
        campaign_name=name,
        validate_only=validate_only,
        checksum=checksum,
    )


# ----------------------------------------------------------------------------
# Shopping
# ----------------------------------------------------------------------------


@campaign_builder_mcp.tool(annotations=_ANN)
def create_shopping_campaign(
    customer_id: str | int,
    name: str,
    daily_budget: float,
    merchant_id: int,
    ad_group_name: str,
    geo_target_ids: list[int],
    language_ids: list[int],
    cpc_bid: float | None = None,
    bidding_strategy: str = "MANUAL_CPC",
    target_roas: float | None = None,
    campaign_priority: int = 0,
    feed_label: str | None = None,
    enable_local: bool = False,
    include_search_partners: bool = False,
    start_date: str | None = None,
    end_date: str | None = None,
    max_daily_budget: float = _DEFAULT_MAX_DAILY_BUDGET,
    login_customer_id: str | int | None = None,
    validate_only: bool = True,
    checksum: str | None = None,
) -> str:
    """Creates a standard Shopping campaign (all products in one ad group) from a linked Merchant Center feed.

    Creates the campaign PAUSED, in one atomic request (all or nothing).

    Propose & Confirm Workflow (`validate_only` and `checksum`):
    1. Call with `validate_only=True` (the default). Google Ads validates the whole request; the tool returns `change_items` and a `checksum` without creating anything.
    2. Present the `change_items` to the user and wait for explicit approval.
    3. Only after confirmation, call again with `validate_only=False`, the exact same parameters and the returned `checksum`.
    The Merchant Center account must already be linked to the Google Ads account. All products are included in one ad group; subdivide product groups in Google Ads afterwards.

    Args:
        customer_id: Google Ads Customer ID.
        name: Campaign name.
        daily_budget: Daily budget in account currency.
        merchant_id: Linked Merchant Center ID.
        ad_group_name: Ad group name.
        geo_target_ids: Location IDs.
        language_ids: Language IDs.
        cpc_bid: Default max CPC for the ad group (needed for MANUAL_CPC).
        bidding_strategy: MANUAL_CPC (default), MAXIMIZE_CLICKS, TARGET_ROAS or MAXIMIZE_CONVERSION_VALUE.
        target_roas: Target ROAS ratio (TARGET_ROAS, or optional for MAXIMIZE_CONVERSION_VALUE).
        campaign_priority: 0 (low), 1 (medium) or 2 (high).
        feed_label: Optional Merchant Center feed label (country) to use.
        enable_local: Include local inventory ads. Default False.
        include_search_partners: Serve on Search partners. Default False.
        start_date: Optional start date YYYY-MM-DD.
        end_date: Optional end date YYYY-MM-DD.
        max_daily_budget: Typo guard. Default 300.
        login_customer_id: Optional manager customer ID.
        validate_only: If True (default), validates and proposes only.
        checksum: Required when `validate_only=False`.
    """
    cid, ga_client = _prepare(customer_id, login_customer_id)
    name = _check_name(name)
    ag_name = _check_name(ad_group_name)
    budget_micros = _check_budget(daily_budget, max_daily_budget)
    geo = _check_ids("geo_target_ids", geo_target_ids, True)
    langs = _check_ids("language_ids", language_ids, True)
    if not merchant_id or merchant_id <= 0:
        raise ToolError("Error: 'merchant_id' must be a positive number.")
    if campaign_priority not in (0, 1, 2):
        raise ToolError("Error: 'campaign_priority' must be 0, 1 or 2.")
    if bidding_strategy == "MANUAL_CPC" and cpc_bid is None:
        raise ToolError("Error: MANUAL_CPC needs 'cpc_bid'.")

    builder = _Builder(ga_client, cid)
    campaign = _add_budget_and_campaign(
        builder,
        name=name,
        channel_type="SHOPPING",
        daily_budget_micros=budget_micros,
        strategy=bidding_strategy,
        allowed_strategies={
            "MANUAL_CPC",
            "MAXIMIZE_CLICKS",
            "TARGET_ROAS",
            "MAXIMIZE_CONVERSION_VALUE",
        },
        target_cpa=None,
        target_roas=target_roas,
        start_date=start_date,
        end_date=end_date,
    )
    campaign.shopping_setting.merchant_id = int(merchant_id)
    campaign.shopping_setting.campaign_priority = campaign_priority
    campaign.shopping_setting.enable_local = enable_local
    if feed_label:
        campaign.shopping_setting.feed_label = feed_label
    campaign.network_settings.target_google_search = True
    campaign.network_settings.target_search_network = include_search_partners
    _add_targeting(builder, geo, langs)

    ag_rn = _add_ad_group(
        builder,
        ag_name,
        "SHOPPING_PRODUCT_ADS",
        cpc_bid if bidding_strategy == "MANUAL_CPC" else None,
    )
    aga = builder.op("ad_group_ad_operation").ad_group_ad_operation.create
    aga.ad_group = ag_rn
    aga.status = ga_client.enums.AdGroupAdStatusEnum.PAUSED
    ga_client.copy_from(aga.ad.shopping_product_ad, ga_client.get_type("ShoppingProductAdInfo"))

    crit = builder.op("ad_group_criterion_operation").ad_group_criterion_operation.create
    crit.ad_group = ag_rn
    crit.status = ga_client.enums.AdGroupCriterionStatusEnum.ENABLED
    crit.listing_group.type_ = ga_client.enums.ListingGroupTypeEnum.UNIT
    if bidding_strategy == "MANUAL_CPC":
        crit.cpc_bid_micros = int(round(cpc_bid * _MICROS))
    builder.note(
        "Shopping setup",
        ag_name,
        {
            "Merchant Center ID": merchant_id,
            "priority": campaign_priority,
            "feed label": feed_label,
            "product groups": "all products (one group)",
            "local inventory": enable_local,
            "max CPC": cpc_bid,
        },
    )
    return _finish(
        builder=builder,
        customer_id=cid,
        ga_client=ga_client,
        campaign_name=name,
        validate_only=validate_only,
        checksum=checksum,
    )


# ----------------------------------------------------------------------------
# Video
# ----------------------------------------------------------------------------


@campaign_builder_mcp.tool(annotations=_ANN)
def create_video_campaign(
    customer_id: str | int,
    name: str,
    daily_budget: float,
    ad_group_name: str,
    final_url: str,
    video_asset_ids: list[int],
    headlines: list[str],
    long_headlines: list[str],
    descriptions: list[str],
    business_name: str,
    geo_target_ids: list[int],
    language_ids: list[int],
    call_to_action: str | None = None,
    bidding_strategy: str = "MAXIMIZE_CONVERSIONS",
    target_cpa: float | None = None,
    logo_asset_ids: list[int] | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    max_daily_budget: float = _DEFAULT_MAX_DAILY_BUDGET,
    login_customer_id: str | int | None = None,
    validate_only: bool = True,
    checksum: str | None = None,
) -> str:
    """Creates a YouTube video campaign with one ad group and one video responsive ad.

    Creates the campaign PAUSED, in one atomic request (all or nothing).

    Propose & Confirm Workflow (`validate_only` and `checksum`):
    1. Call with `validate_only=True` (the default). Google Ads validates the whole request; the tool returns `change_items` and a `checksum` without creating anything.
    2. Present the `change_items` to the user and wait for explicit approval.
    3. Only after confirmation, call again with `validate_only=False`, the exact same parameters and the returned `checksum`.
    Video assets (YouTube) must already exist in the account. Reach-focused video formats (bumper, non-skippable, target CPM sequences) are not covered by this tool.

    Args:
        customer_id: Google Ads Customer ID.
        name: Campaign name.
        daily_budget: Daily budget in account currency.
        ad_group_name: Ad group name.
        final_url: Landing page URL.
        video_asset_ids: YouTube video asset IDs (1 to 5).
        headlines: 1 to 5 headlines, max 30 chars.
        long_headlines: 1 to 5 long headlines, max 90 chars.
        descriptions: 1 to 5 descriptions, max 90 chars.
        business_name: Max 25 chars.
        geo_target_ids: Location IDs.
        language_ids: Language IDs.
        call_to_action: Optional call-to-action text, max 15 chars (for example "Learn more").
        bidding_strategy: MAXIMIZE_CONVERSIONS (default; optional target_cpa), TARGET_CPA or MANUAL_CPV.
        target_cpa: Optional target CPA.
        logo_asset_ids: Optional logo image asset IDs.
        start_date: Optional start date YYYY-MM-DD.
        end_date: Optional end date YYYY-MM-DD.
        max_daily_budget: Typo guard. Default 300.
        login_customer_id: Optional manager customer ID.
        validate_only: If True (default), validates and proposes only.
        checksum: Required when `validate_only=False`.
    """
    cid, ga_client = _prepare(customer_id, login_customer_id)
    name = _check_name(name)
    ag_name = _check_name(ad_group_name)
    url = _check_url(final_url)
    budget_micros = _check_budget(daily_budget, max_daily_budget)
    geo = _check_ids("geo_target_ids", geo_target_ids, True)
    langs = _check_ids("language_ids", language_ids, True)
    videos = _check_ids("video_asset_ids", video_asset_ids, True)
    if len(videos) > 5:
        raise ToolError("Error: at most 5 videos.")
    logos = _check_ids("logo_asset_ids", logo_asset_ids, False)
    heads = _check_text_list("headlines", headlines, 1, 5, 30)
    longs = _check_text_list("long_headlines", long_headlines, 1, 5, 90)
    descs = _check_text_list("descriptions", descriptions, 1, 5, 90)
    biz = _check_text_list("business_name", [business_name], 1, 1, 25)[0]
    cta = None
    if call_to_action:
        cta = _check_text_list("call_to_action", [call_to_action], 1, 1, 15)[0]
    _check_assets_exist(ga_client, cid, videos, {"YOUTUBE_VIDEO"})
    _check_assets_exist(ga_client, cid, logos, {"IMAGE"})

    builder = _Builder(ga_client, cid)
    _add_budget_and_campaign(
        builder,
        name=name,
        channel_type="VIDEO",
        daily_budget_micros=budget_micros,
        strategy=bidding_strategy,
        allowed_strategies={"MAXIMIZE_CONVERSIONS", "TARGET_CPA", "MANUAL_CPV"},
        target_cpa=target_cpa,
        target_roas=None,
        start_date=start_date,
        end_date=end_date,
    )
    _add_targeting(builder, geo, langs)

    ag_rn = _add_ad_group(builder, ag_name, "VIDEO_RESPONSIVE")
    ad = _new_ad(builder, ag_rn, url)
    vra = ad.video_responsive_ad
    for h in heads:
        vra.headlines.append(_ad_text(ga_client, h))
    for h in longs:
        vra.long_headlines.append(_ad_text(ga_client, h))
    for d in descs:
        vra.descriptions.append(_ad_text(ga_client, d))
    vra.business_name.text = biz
    for asset_id in videos:
        vra.videos.append(_ad_video(ga_client, builder, asset_id))
    for asset_id in logos:
        vra.logo_images.append(_ad_image(ga_client, builder, asset_id))
    if cta:
        vra.call_to_actions.append(_ad_text(ga_client, cta))

    builder.note(
        "Video responsive ad",
        ag_name,
        {
            "final URL": url,
            "video IDs": videos,
            "headlines": heads,
            "long headlines": longs,
            "descriptions": descs,
            "business name": biz,
            "logo IDs": logos or None,
            "call to action": cta,
        },
    )
    return _finish(
        builder=builder,
        customer_id=cid,
        ga_client=ga_client,
        campaign_name=name,
        validate_only=validate_only,
        checksum=checksum,
    )
