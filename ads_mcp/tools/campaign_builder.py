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

"""Tool that creates a complete Google Search campaign in one reviewed step.

``create_search_campaign`` builds the budget, the campaign, its targeting, the
ad groups, keywords, negative keywords, responsive search ads and optional
sitelinks and callouts as ONE atomic request, so a failure never leaves a
half-built campaign behind.

Safety rules, all enforced in code and not only in the description:

* The campaign is always created PAUSED. This tool cannot create an enabled
  campaign; the user switches it on after reviewing it in Google Ads.
* ``validate_only=True`` (the default) runs the full request through the Google
  Ads API validation, shows every item that would be created (including all ad
  copy) and returns a checksum. Only a second call with ``validate_only=False``,
  identical parameters and that checksum creates anything.
* A daily budget above ``max_daily_budget`` is refused.
* Nothing is ever removed or edited by this tool.

The tool is registered on the existing ``campaigns`` sub-server, so it is
exposed as ``campaigns_create_search_campaign`` and needs no extra namespace.
"""

from datetime import date
from enum import Enum
import re

from fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

from ads_mcp import propose_and_confirm as pac
from ads_mcp.tools.campaigns import campaigns_mcp
import ads_mcp.utils as utils

_MICROS = 1_000_000
_DEFAULT_MAX_DAILY_BUDGET = 100.0

_MAX_HEADLINE_LEN = 30
_MAX_DESCRIPTION_LEN = 90
_MAX_PATH_LEN = 15
_MAX_KEYWORD_LEN = 80
_MAX_KEYWORD_WORDS = 10
_MAX_SITELINK_TEXT = 25
_MAX_SITELINK_DESC = 35
_MAX_CALLOUT_LEN = 25
_MAX_CAMPAIGN_NAME = 255
_MAX_AD_GROUP_NAME = 255

_RESOURCE_PREFIX = "customers/{cid}/{kind}/{temp_id}"


class MatchType(str, Enum):
    """Keyword match types."""

    EXACT = "EXACT"
    PHRASE = "PHRASE"
    BROAD = "BROAD"


class BiddingStrategy(str, Enum):
    """Bid strategies supported when creating a Search campaign."""

    MAXIMIZE_CONVERSIONS = "MAXIMIZE_CONVERSIONS"
    MAXIMIZE_CONVERSION_VALUE = "MAXIMIZE_CONVERSION_VALUE"
    TARGET_CPA = "TARGET_CPA"
    TARGET_ROAS = "TARGET_ROAS"
    MAXIMIZE_CLICKS = "MAXIMIZE_CLICKS"
    MANUAL_CPC = "MANUAL_CPC"


class LocationOption(str, Enum):
    """Who the location targeting reaches."""

    PRESENCE = "PRESENCE"
    PRESENCE_OR_INTEREST = "PRESENCE_OR_INTEREST"


class Keyword(BaseModel):
    """A keyword or negative keyword."""

    text: str = Field(description="Keyword text, without brackets or quotes.")
    match_type: MatchType = Field(
        default=MatchType.PHRASE,
        description="EXACT, PHRASE or BROAD. Defaults to PHRASE.",
    )


class AdText(BaseModel):
    """One headline or description of a responsive search ad."""

    text: str
    pin: int | None = Field(
        default=None,
        description=(
            "Optional. Pin this text to a position: 1-3 for headlines, 1-2 "
            "for descriptions. Leave empty to let Google rotate it."
        ),
    )


class ResponsiveSearchAd(BaseModel):
    """A responsive search ad."""

    final_url: str = Field(description="Landing page, starting with https://")
    headlines: list[AdText] = Field(
        description="3 to 15 headlines, each up to 30 characters."
    )
    descriptions: list[AdText] = Field(
        description="2 to 4 descriptions, each up to 90 characters."
    )
    path1: str | None = Field(
        default=None, description="Optional display path, up to 15 characters."
    )
    path2: str | None = Field(
        default=None,
        description="Optional second display path; needs path1. Up to 15 characters.",
    )


class AdGroup(BaseModel):
    """An ad group with its keywords and ads."""

    name: str
    keywords: list[Keyword] = Field(description="At least one keyword.")
    ads: list[ResponsiveSearchAd] = Field(
        description="At least one responsive search ad."
    )
    negative_keywords: list[Keyword] = Field(default_factory=list)
    cpc_bid: float | None = Field(
        default=None,
        description=(
            "Optional default max CPC in account currency. Only used with "
            "MANUAL_CPC or MAXIMIZE_CLICKS."
        ),
    )


class Sitelink(BaseModel):
    """A sitelink extension."""

    link_text: str = Field(description="Up to 25 characters.")
    final_url: str
    description1: str | None = Field(
        default=None, description="Up to 35 characters. Needs description2."
    )
    description2: str | None = Field(
        default=None, description="Up to 35 characters. Needs description1."
    )


def _err(message: str) -> ToolError:
    return ToolError(f"Error: {message}")


def _clean_text(value: str, label: str) -> str:
    cleaned = (value or "").strip()
    if not cleaned:
        raise _err(f"{label} cannot be empty.")
    return cleaned


def _check_url(url: str, label: str) -> str:
    cleaned = _clean_text(url, label)
    if not re.match(r"^https?://[^\s/]+", cleaned, re.IGNORECASE):
        raise _err(f"{label} must start with http:// or https:// ('{url}').")
    return cleaned


def _check_ids(values: list[int] | None, label: str) -> list[int]:
    if not values:
        raise _err(f"At least one {label} is required.")
    out: list[int] = []
    for value in values:
        if int(value) <= 0:
            raise _err(f"{label} values must be positive numbers.")
        if int(value) not in out:
            out.append(int(value))
    return out


def _check_keyword(keyword: Keyword, label: str) -> str:
    text = _clean_text(keyword.text, f"{label} text")
    if re.search(r"[\[\]\"]", text):
        raise _err(
            f"{label} '{text}' contains brackets or quotes. Give the plain "
            "text and set 'match_type' instead."
        )
    if len(text) > _MAX_KEYWORD_LEN:
        raise _err(
            f"{label} '{text}' is {len(text)} characters; the limit is "
            f"{_MAX_KEYWORD_LEN}."
        )
    if len(text.split()) > _MAX_KEYWORD_WORDS:
        raise _err(
            f"{label} '{text}' has more than {_MAX_KEYWORD_WORDS} words."
        )
    return text


def _check_ad_texts(
    items: list[AdText],
    label: str,
    min_count: int,
    max_count: int,
    max_len: int,
    max_pin: int,
) -> list[tuple[str, int | None]]:
    if not (min_count <= len(items) <= max_count):
        raise _err(
            f"A responsive search ad needs {min_count} to {max_count} "
            f"{label}s; got {len(items)}."
        )
    seen: set[str] = set()
    out: list[tuple[str, int | None]] = []
    for item in items:
        text = _clean_text(item.text, label)
        if len(text) > max_len:
            raise _err(
                f"{label} '{text}' is {len(text)} characters; the limit is "
                f"{max_len}."
            )
        key = text.casefold()
        if key in seen:
            raise _err(f"Duplicate {label} '{text}'.")
        seen.add(key)
        if item.pin is not None and not (1 <= item.pin <= max_pin):
            raise _err(
                f"{label} '{text}' has pin {item.pin}; pins for {label}s "
                f"go from 1 to {max_pin}."
            )
        out.append((text, item.pin))
    return out


def _check_ad(ad: ResponsiveSearchAd, where: str):
    url = _check_url(ad.final_url, f"{where}: final_url")
    headlines = _check_ad_texts(
        ad.headlines, "headline", 3, 15, _MAX_HEADLINE_LEN, 3
    )
    descriptions = _check_ad_texts(
        ad.descriptions, "description", 2, 4, _MAX_DESCRIPTION_LEN, 2
    )
    path1 = (ad.path1 or "").strip() or None
    path2 = (ad.path2 or "").strip() or None
    if path2 and not path1:
        raise _err(f"{where}: 'path2' needs 'path1'.")
    for label, path in (("path1", path1), ("path2", path2)):
        if path and len(path) > _MAX_PATH_LEN:
            raise _err(
                f"{where}: {label} '{path}' is {len(path)} characters; the "
                f"limit is {_MAX_PATH_LEN}."
            )
    return url, headlines, descriptions, path1, path2


def _check_date(value: str | None, label: str) -> str | None:
    if not value:
        return None
    try:
        parsed = date.fromisoformat(value.strip())
    except ValueError as exc:
        raise _err(f"{label} must be YYYY-MM-DD ('{value}').") from exc
    return parsed.isoformat()


def _micros(amount: float) -> int:
    return int(round(float(amount) * _MICROS))


def _fmt_keyword(text: str, match_type: MatchType | str) -> str:
    mt = match_type.value if isinstance(match_type, Enum) else str(match_type)
    if mt == "EXACT":
        return f"[{text}]"
    if mt == "PHRASE":
        return f'"{text}"'
    return text


@campaigns_mcp.tool(
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False)
)
def create_search_campaign(
    customer_id: str | int,
    campaign_name: str,
    daily_budget: float,
    bidding_strategy: BiddingStrategy,
    location_ids: list[int],
    language_ids: list[int],
    ad_groups: list[AdGroup],
    target_cpa: float | None = None,
    target_roas: float | None = None,
    max_cpc_ceiling: float | None = None,
    include_search_partners: bool = False,
    location_option: LocationOption = LocationOption.PRESENCE,
    excluded_location_ids: list[int] | None = None,
    campaign_negative_keywords: list[Keyword] | None = None,
    sitelinks: list[Sitelink] | None = None,
    callouts: list[str] | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    tracking_url_template: str | None = None,
    final_url_suffix: str | None = None,
    contains_eu_political_advertising: bool = False,
    max_daily_budget: float = _DEFAULT_MAX_DAILY_BUDGET,
    login_customer_id: str | int | None = None,
    validate_only: bool = True,
    checksum: str | None = None,
) -> str:
    """Creates a complete, PAUSED Google Search campaign: budget, campaign, targeting, ad groups, keywords, responsive search ads and optional sitelinks and callouts.

    Everything is created in one all-or-nothing request. The campaign is ALWAYS created paused; it never starts spending until the user enables it. Nothing is edited or removed.

    Propose & Confirm Workflow (`validate_only` and `checksum`):
    1. Call with `validate_only=True` (the default). The full request is validated by the Google Ads API and the tool returns `change_items` listing everything that would be created (including every headline, description and keyword) plus a `checksum`. Nothing is created.
    2. Present the `change_items` to the user and wait for explicit approval.
    3. Only after confirmation, call again with `validate_only=False`, the exact same parameters and the returned `checksum`.

    Args:
        customer_id: Google Ads Customer ID (digits or hyphenated).
        campaign_name: Name of the new campaign.
        daily_budget: Daily budget in the account's currency units (for example 20.0). The budget is created exclusively for this campaign (not shared).
        bidding_strategy: MAXIMIZE_CONVERSIONS (optional `target_cpa`), MAXIMIZE_CONVERSION_VALUE (optional `target_roas`), TARGET_CPA (needs `target_cpa`), TARGET_ROAS (needs `target_roas`), MAXIMIZE_CLICKS (optional `max_cpc_ceiling`) or MANUAL_CPC (ad groups may set `cpc_bid`).
        location_ids: Geo target constant IDs to target (look them up with the search tool on the `geo_target_constant` resource). At least one is required so the campaign never defaults to all countries.
        language_ids: Language constant IDs (for example 1000 for English, 1022 for Greek). At least one is required.
        ad_groups: One or more ad groups, each with keywords and at least one responsive search ad.
        target_cpa: Target CPA in account currency, for TARGET_CPA or MAXIMIZE_CONVERSIONS.
        target_roas: Target ROAS as a ratio (3.5 means 350%), for TARGET_ROAS or MAXIMIZE_CONVERSION_VALUE.
        max_cpc_ceiling: Maximum CPC limit for MAXIMIZE_CLICKS, in account currency.
        include_search_partners: Also show ads on Google search partner sites. Default false. The Display Network is never included.
        location_option: PRESENCE (people in the location, default) or PRESENCE_OR_INTEREST (people in or interested in it).
        excluded_location_ids: Optional geo target constant IDs to exclude.
        campaign_negative_keywords: Optional negative keywords applied to the whole campaign.
        sitelinks: Optional sitelink extensions for the campaign.
        callouts: Optional callout texts (up to 25 characters each).
        start_date: Optional start date, YYYY-MM-DD.
        end_date: Optional end date, YYYY-MM-DD.
        tracking_url_template: Optional campaign-level tracking template.
        final_url_suffix: Optional campaign-level final URL suffix (for example utm parameters).
        contains_eu_political_advertising: Declare whether the campaign contains EU political advertising. Default false.
        max_daily_budget: Safety cap. A `daily_budget` above this is refused. Default 100.
        login_customer_id: Optional manager customer ID to use as the login-customer-id header.
        validate_only: If True (default), only validates and proposes. If False, creates and requires `checksum`.
        checksum: Checksum from the prior `validate_only=True` call. Required when `validate_only=False`.
    """
    cid = utils.clean_customer_id(customer_id)
    if not cid:
        raise _err("'customer_id' must contain digits.")

    # ---- local validation: clear messages before any API call ----
    name = _clean_text(campaign_name, "campaign_name")
    if len(name) > _MAX_CAMPAIGN_NAME:
        raise _err(f"campaign_name is longer than {_MAX_CAMPAIGN_NAME}.")

    if daily_budget <= 0:
        raise _err("'daily_budget' must be greater than zero.")
    if max_daily_budget <= 0:
        raise _err("'max_daily_budget' must be greater than zero.")
    if daily_budget > max_daily_budget + 1e-9:
        raise _err(
            f"'daily_budget' {daily_budget:g} is above the safety cap "
            f"'max_daily_budget' {max_daily_budget:g}. If this is intended, "
            "repeat the call with a larger 'max_daily_budget'."
        )

    strategy = (
        bidding_strategy.value
        if isinstance(bidding_strategy, Enum)
        else str(bidding_strategy).upper()
    )
    if strategy not in BiddingStrategy.__members__:
        raise _err(f"Unsupported bidding_strategy '{bidding_strategy}'.")
    if strategy == "TARGET_CPA" and not target_cpa:
        raise _err("TARGET_CPA needs 'target_cpa'.")
    if strategy == "TARGET_ROAS" and not target_roas:
        raise _err("TARGET_ROAS needs 'target_roas'.")
    if target_cpa is not None and strategy not in (
        "TARGET_CPA",
        "MAXIMIZE_CONVERSIONS",
    ):
        raise _err(
            f"'target_cpa' cannot be used with {strategy}; it applies to "
            "TARGET_CPA or MAXIMIZE_CONVERSIONS."
        )
    if target_roas is not None and strategy not in (
        "TARGET_ROAS",
        "MAXIMIZE_CONVERSION_VALUE",
    ):
        raise _err(
            f"'target_roas' cannot be used with {strategy}; it applies to "
            "TARGET_ROAS or MAXIMIZE_CONVERSION_VALUE."
        )
    if max_cpc_ceiling is not None and strategy != "MAXIMIZE_CLICKS":
        raise _err("'max_cpc_ceiling' only applies to MAXIMIZE_CLICKS.")
    for label, value in (
        ("target_cpa", target_cpa),
        ("target_roas", target_roas),
        ("max_cpc_ceiling", max_cpc_ceiling),
    ):
        if value is not None and value <= 0:
            raise _err(f"'{label}' must be greater than zero.")

    locations = _check_ids(location_ids, "location_id")
    languages = _check_ids(language_ids, "language_id")
    excluded = (
        _check_ids(excluded_location_ids, "excluded location id")
        if excluded_location_ids
        else []
    )
    if set(excluded) & set(locations):
        raise _err("A location cannot be both targeted and excluded.")

    start = _check_date(start_date, "start_date")
    end = _check_date(end_date, "end_date")
    if start and end and end < start:
        raise _err("'end_date' is before 'start_date'.")

    if not ad_groups:
        raise _err("At least one ad group is required.")

    checked_groups = []
    seen_group_names: set[str] = set()
    for index, group in enumerate(ad_groups, start=1):
        gname = _clean_text(group.name, f"ad group {index} name")
        if len(gname) > _MAX_AD_GROUP_NAME:
            raise _err(f"Ad group '{gname}' name is too long.")
        if gname.casefold() in seen_group_names:
            raise _err(f"Duplicate ad group name '{gname}'.")
        seen_group_names.add(gname.casefold())
        where = f"Ad group '{gname}'"
        if not group.keywords:
            raise _err(f"{where} needs at least one keyword.")
        if not group.ads:
            raise _err(f"{where} needs at least one responsive search ad.")
        if group.cpc_bid is not None:
            if group.cpc_bid <= 0:
                raise _err(f"{where}: 'cpc_bid' must be greater than zero.")
            if strategy not in ("MANUAL_CPC", "MAXIMIZE_CLICKS"):
                raise _err(
                    f"{where}: 'cpc_bid' only applies to MANUAL_CPC or "
                    "MAXIMIZE_CLICKS."
                )
        keywords = []
        seen_kw: set[tuple[str, str]] = set()
        for kw in group.keywords:
            text = _check_keyword(kw, f"{where} keyword")
            key = (text.casefold(), kw.match_type.value)
            if key in seen_kw:
                raise _err(f"{where}: duplicate keyword {_fmt_keyword(text, kw.match_type)}.")
            seen_kw.add(key)
            keywords.append((text, kw.match_type))
        negatives = [
            (_check_keyword(kw, f"{where} negative keyword"), kw.match_type)
            for kw in group.negative_keywords
        ]
        ads = [
            _check_ad(ad, f"{where}, ad {ad_index}")
            for ad_index, ad in enumerate(group.ads, start=1)
        ]
        checked_groups.append((gname, group.cpc_bid, keywords, negatives, ads))

    campaign_negatives = [
        (_check_keyword(kw, "Campaign negative keyword"), kw.match_type)
        for kw in (campaign_negative_keywords or [])
    ]

    checked_sitelinks = []
    for sitelink in sitelinks or []:
        text = _clean_text(sitelink.link_text, "Sitelink link_text")
        if len(text) > _MAX_SITELINK_TEXT:
            raise _err(
                f"Sitelink '{text}' is {len(text)} characters; the limit is "
                f"{_MAX_SITELINK_TEXT}."
            )
        d1 = (sitelink.description1 or "").strip() or None
        d2 = (sitelink.description2 or "").strip() or None
        if bool(d1) != bool(d2):
            raise _err(
                f"Sitelink '{text}': give both description1 and description2, "
                "or neither."
            )
        for d in (d1, d2):
            if d and len(d) > _MAX_SITELINK_DESC:
                raise _err(
                    f"Sitelink '{text}': description '{d}' is {len(d)} "
                    f"characters; the limit is {_MAX_SITELINK_DESC}."
                )
        checked_sitelinks.append(
            (text, _check_url(sitelink.final_url, f"Sitelink '{text}' final_url"), d1, d2)
        )

    checked_callouts = []
    for callout in callouts or []:
        text = _clean_text(callout, "Callout")
        if len(text) > _MAX_CALLOUT_LEN:
            raise _err(
                f"Callout '{text}' is {len(text)} characters; the limit is "
                f"{_MAX_CALLOUT_LEN}."
            )
        if text.casefold() in [c.casefold() for c in checked_callouts]:
            raise _err(f"Duplicate callout '{text}'.")
        checked_callouts.append(text)

    # ---- build the single atomic request ----
    ga_client = utils.get_googleads_client(login_customer_id=login_customer_id)
    enums = ga_client.enums
    ga_service = utils.get_googleads_service_from_client(
        ga_client, "GoogleAdsService"
    )

    budget_rn = _RESOURCE_PREFIX.format(
        cid=cid, kind="campaignBudgets", temp_id=-1
    )
    campaign_rn = _RESOURCE_PREFIX.format(cid=cid, kind="campaigns", temp_id=-2)
    next_temp = [-3]

    def temp_rn(kind: str) -> str:
        rn = _RESOURCE_PREFIX.format(cid=cid, kind=kind, temp_id=next_temp[0])
        next_temp[0] -= 1
        return rn

    operations = []

    def new_op():
        op = ga_client.get_type("MutateOperation")
        operations.append(op)
        return op

    # budget
    budget = new_op().campaign_budget_operation.create
    budget.resource_name = budget_rn
    budget.name = f"{name} budget"
    budget.amount_micros = _micros(daily_budget)
    budget.delivery_method = enums.BudgetDeliveryMethodEnum.STANDARD
    budget.explicitly_shared = False

    # campaign (always PAUSED)
    campaign = new_op().campaign_operation.create
    campaign.resource_name = campaign_rn
    campaign.name = name
    campaign.status = enums.CampaignStatusEnum.PAUSED
    campaign.advertising_channel_type = (
        enums.AdvertisingChannelTypeEnum.SEARCH
    )
    campaign.campaign_budget = budget_rn
    campaign.network_settings.target_google_search = True
    campaign.network_settings.target_search_network = bool(
        include_search_partners
    )
    campaign.network_settings.target_content_network = False
    campaign.geo_target_type_setting.positive_geo_target_type = getattr(
        enums.PositiveGeoTargetTypeEnum, LocationOption(location_option).value
    )
    campaign.contains_eu_political_advertising = (
        enums.EuPoliticalAdvertisingStatusEnum.CONTAINS_EU_POLITICAL_ADVERTISING
        if contains_eu_political_advertising
        else enums.EuPoliticalAdvertisingStatusEnum.DOES_NOT_CONTAIN_EU_POLITICAL_ADVERTISING
    )
    if start:
        campaign.start_date_time = f"{start} 00:00:00"
    if end:
        campaign.end_date_time = f"{end} 23:59:59"
    if tracking_url_template:
        campaign.tracking_url_template = tracking_url_template.strip()
    if final_url_suffix:
        campaign.final_url_suffix = final_url_suffix.strip()

    if strategy == "MAXIMIZE_CONVERSIONS":
        campaign.maximize_conversions.target_cpa_micros = (
            _micros(target_cpa) if target_cpa else 0
        )
    elif strategy == "MAXIMIZE_CONVERSION_VALUE":
        campaign.maximize_conversion_value.target_roas = (
            float(target_roas) if target_roas else 0.0
        )
    elif strategy == "TARGET_CPA":
        campaign.target_cpa.target_cpa_micros = _micros(target_cpa)
    elif strategy == "TARGET_ROAS":
        campaign.target_roas.target_roas = float(target_roas)
    elif strategy == "MAXIMIZE_CLICKS":
        campaign.target_spend.cpc_bid_ceiling_micros = (
            _micros(max_cpc_ceiling) if max_cpc_ceiling else 0
        )
    else:  # MANUAL_CPC
        campaign.manual_cpc.enhanced_cpc_enabled = False

    # campaign targeting
    for geo_id in locations:
        criterion = new_op().campaign_criterion_operation.create
        criterion.campaign = campaign_rn
        criterion.location.geo_target_constant = (
            f"geoTargetConstants/{geo_id}"
        )
    for geo_id in excluded:
        criterion = new_op().campaign_criterion_operation.create
        criterion.campaign = campaign_rn
        criterion.negative = True
        criterion.location.geo_target_constant = (
            f"geoTargetConstants/{geo_id}"
        )
    for lang_id in languages:
        criterion = new_op().campaign_criterion_operation.create
        criterion.campaign = campaign_rn
        criterion.language.language_constant = f"languageConstants/{lang_id}"
    for text, match_type in campaign_negatives:
        criterion = new_op().campaign_criterion_operation.create
        criterion.campaign = campaign_rn
        criterion.negative = True
        criterion.keyword.text = text
        criterion.keyword.match_type = getattr(
            enums.KeywordMatchTypeEnum, match_type.value
        )

    # ad groups, keywords, ads
    for gname, cpc_bid, keywords, negatives, ads in checked_groups:
        group_rn = temp_rn("adGroups")
        ad_group = new_op().ad_group_operation.create
        ad_group.resource_name = group_rn
        ad_group.name = gname
        ad_group.campaign = campaign_rn
        ad_group.status = enums.AdGroupStatusEnum.ENABLED
        ad_group.type_ = enums.AdGroupTypeEnum.SEARCH_STANDARD
        if cpc_bid is not None:
            ad_group.cpc_bid_micros = _micros(cpc_bid)

        for text, match_type in keywords:
            criterion = new_op().ad_group_criterion_operation.create
            criterion.ad_group = group_rn
            criterion.status = enums.AdGroupCriterionStatusEnum.ENABLED
            criterion.keyword.text = text
            criterion.keyword.match_type = getattr(
                enums.KeywordMatchTypeEnum, match_type.value
            )
        for text, match_type in negatives:
            criterion = new_op().ad_group_criterion_operation.create
            criterion.ad_group = group_rn
            criterion.negative = True
            criterion.keyword.text = text
            criterion.keyword.match_type = getattr(
                enums.KeywordMatchTypeEnum, match_type.value
            )
        for url, headlines, descriptions, path1, path2 in ads:
            group_ad = new_op().ad_group_ad_operation.create
            group_ad.ad_group = group_rn
            group_ad.status = enums.AdGroupAdStatusEnum.ENABLED
            group_ad.ad.final_urls.append(url)
            rsa = group_ad.ad.responsive_search_ad
            for text, pin in headlines:
                asset = ga_client.get_type("AdTextAsset")
                asset.text = text
                if pin:
                    asset.pinned_field = getattr(
                        enums.ServedAssetFieldTypeEnum, f"HEADLINE_{pin}"
                    )
                rsa.headlines.append(asset)
            for text, pin in descriptions:
                asset = ga_client.get_type("AdTextAsset")
                asset.text = text
                if pin:
                    asset.pinned_field = getattr(
                        enums.ServedAssetFieldTypeEnum, f"DESCRIPTION_{pin}"
                    )
                rsa.descriptions.append(asset)
            if path1:
                rsa.path1 = path1
            if path2:
                rsa.path2 = path2

    # extensions (assets linked to the campaign)
    for text, url, d1, d2 in checked_sitelinks:
        asset_rn = temp_rn("assets")
        asset = new_op().asset_operation.create
        asset.resource_name = asset_rn
        asset.final_urls.append(url)
        asset.sitelink_asset.link_text = text
        if d1:
            asset.sitelink_asset.description1 = d1
            asset.sitelink_asset.description2 = d2
        link = new_op().campaign_asset_operation.create
        link.campaign = campaign_rn
        link.asset = asset_rn
        link.field_type = enums.AssetFieldTypeEnum.SITELINK
    for text in checked_callouts:
        asset_rn = temp_rn("assets")
        asset = new_op().asset_operation.create
        asset.resource_name = asset_rn
        asset.callout_asset.callout_text = text
        link = new_op().campaign_asset_operation.create
        link.campaign = campaign_rn
        link.asset = asset_rn
        link.field_type = enums.AssetFieldTypeEnum.CALLOUT

    # ---- the review list the user sees ----
    n_keywords = sum(len(g[2]) for g in checked_groups)
    n_ads = sum(len(g[4]) for g in checked_groups)
    fields: dict[str, object] = {
        "Status": "PAUSED (cannot be created enabled)",
        "Campaign type": "Search",
        "Daily budget": f"{daily_budget:g} (not shared)",
        "Bidding": strategy
        + (f", target CPA {target_cpa:g}" if target_cpa else "")
        + (f", target ROAS {target_roas:g}" if target_roas else "")
        + (f", max CPC {max_cpc_ceiling:g}" if max_cpc_ceiling else ""),
        "Networks": "Google Search"
        + (" + Search partners" if include_search_partners else "")
        + " (no Display Network)",
        "Locations": ", ".join(str(i) for i in locations)
        + f" ({LocationOption(location_option).value})",
        "Excluded locations": ", ".join(str(i) for i in excluded) or None,
        "Languages": ", ".join(str(i) for i in languages),
        "EU political advertising": (
            "Contains" if contains_eu_political_advertising else "Does not contain"
        ),
        "Start date": start,
        "End date": end,
        "Tracking template": tracking_url_template,
        "Final URL suffix": final_url_suffix,
        "Campaign negative keywords": ", ".join(
            _fmt_keyword(t, m) for t, m in campaign_negatives
        )
        or None,
        "Sitelinks": "; ".join(
            f"{t} -> {u}" + (f" ({a} / {b})" if a else "")
            for t, u, a, b in checked_sitelinks
        )
        or None,
        "Callouts": "; ".join(checked_callouts) or None,
        "Totals": (
            f"{len(checked_groups)} ad group(s), {n_keywords} keyword(s), "
            f"{n_ads} ad(s)"
        ),
    }
    change_items = pac.build_change_items(
        operation="CREATE",
        entity_readable="Search campaign",
        primary_key_readable=name,
        fields=fields,
    )
    for gname, cpc_bid, keywords, negatives, ads in checked_groups:
        change_items += pac.build_change_items(
            operation="CREATE",
            entity_readable="Ad group",
            primary_key_readable=f"{name} > {gname}",
            fields={
                "Default max CPC": f"{cpc_bid:g}" if cpc_bid else None,
                "Keywords": ", ".join(_fmt_keyword(t, m) for t, m in keywords),
                "Negative keywords": ", ".join(
                    _fmt_keyword(t, m) for t, m in negatives
                )
                or None,
            },
        )
        for ad_index, (url, headlines, descriptions, p1, p2) in enumerate(
            ads, start=1
        ):
            def fmt(items):
                return " | ".join(
                    t + (f" [pin {p}]" if p else "") for t, p in items
                )

            change_items += pac.build_change_items(
                operation="CREATE",
                entity_readable="Responsive search ad",
                primary_key_readable=f"{name} > {gname} > ad {ad_index}",
                fields={
                    "Final URL": url,
                    "Display path": "/".join(p for p in (p1, p2) if p) or None,
                    "Headlines": fmt(headlines),
                    "Descriptions": fmt(descriptions),
                },
            )

    request = ga_client.get_type("MutateGoogleAdsRequest")
    request.customer_id = cid
    request.mutate_operations.extend(operations)
    request.partial_failure = False

    def _validate() -> None:
        request.validate_only = True
        ga_service.mutate(request=request)

    def _commit() -> str:
        request.validate_only = False
        response = ga_service.mutate(request=request)
        campaign_resource = ""
        for item in response.mutate_operation_responses:
            if item.campaign_result.resource_name:
                campaign_resource = item.campaign_result.resource_name
                break
        campaign_id = utils.extract_id(campaign_resource) if campaign_resource else "?"
        return (
            f"Successfully created PAUSED Search campaign '{name}' "
            f"(ID {campaign_id}) with {len(checked_groups)} ad group(s), "
            f"{n_keywords} keyword(s) and {n_ads} ad(s). It is not running: "
            "review it in Google Ads and enable it when ready."
        )

    return pac.propose_and_confirm(
        customer_id=cid,
        validate_only=validate_only,
        checksum=checksum,
        operation_payload=operations,
        change_items=change_items,
        validate_fn=_validate,
        commit_fn=_commit,
        error_prefix="Failed to create Search campaign",
    )
