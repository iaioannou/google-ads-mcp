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

"""Tools for working inside existing campaigns: keywords, ads and statuses.

All tools use the propose-and-confirm workflow (``validate_only=True`` first,
then the same call with ``validate_only=False`` and the returned checksum). New
ads are created PAUSED. Nothing here can remove or delete anything.
"""

from enum import Enum
from typing import Any

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations

from ads_mcp import propose_and_confirm as pac
from ads_mcp.tools.campaign_builder import (
    Keyword,
    ResponsiveSearchAd,
    _ad_text,
    _check_text_list,
    _check_url,
    _enum,
)
import ads_mcp.utils as utils

ad_management_mcp = FastMCP("ad_management")

_ANN = ToolAnnotations(readOnlyHint=False, destructiveHint=False)
_MAX_KEYWORDS = 200


class Status(str, Enum):
    """Statuses that can be set. REMOVED is intentionally not supported."""

    ENABLED = "ENABLED"
    PAUSED = "PAUSED"


def _id(label: str, value: str | int) -> str:
    cleaned = utils.clean_customer_id(value)
    if not cleaned:
        raise ToolError(f"Error: '{label}' must contain digits.")
    return cleaned


def _status_value(status: Any) -> str:
    value = status.value if isinstance(status, Enum) else str(status).upper()
    if value not in Status.__members__:
        raise ToolError(
            f"Error: Invalid status '{status}'. Must be 'ENABLED' or 'PAUSED'."
        )
    return value


def _first_row(ga_client, customer_id: str, query: str):
    service = utils.get_googleads_service_from_client(
        ga_client, "GoogleAdsService"
    )
    for row in service.search(customer_id=customer_id, query=query):
        return row
    return None


def _read_ad_group(ga_client, cid: str, ad_group_id: str):
    row = _first_row(
        ga_client,
        cid,
        "SELECT ad_group.id, ad_group.name, ad_group.status, "
        "ad_group.type, campaign.id, campaign.name "
        f"FROM ad_group WHERE ad_group.id = {ad_group_id}",
    )
    if row is None:
        raise ToolError(f"Error: Ad group {ad_group_id} not found.")
    if row.ad_group.status.name == "REMOVED":
        raise ToolError(f"Error: Ad group {ad_group_id} is removed.")
    return row


def _mutate(
    *,
    ga_client,
    cid: str,
    operations: list,
    items: list,
    validate_only: bool,
    checksum: str | None,
    done_message: str,
    error_prefix: str,
) -> str:
    service = utils.get_googleads_service_from_client(
        ga_client, "GoogleAdsService"
    )

    def _request(validate: bool):
        request = ga_client.get_type("MutateGoogleAdsRequest")
        request.customer_id = cid
        request.validate_only = validate
        request.partial_failure = False
        request.mutate_operations.extend(operations)
        return request

    def _commit() -> str:
        service.mutate(request=_request(False))
        return done_message

    return pac.propose_and_confirm(
        customer_id=cid,
        validate_only=validate_only,
        checksum=checksum,
        operation_payload={"operations": operations},
        change_items=items,
        validate_fn=lambda: service.mutate(request=_request(True)),
        commit_fn=_commit,
        error_prefix=error_prefix,
    )


def _keyword_ops(ga_client, keywords: list[Keyword]):
    if not keywords:
        raise ToolError("Error: 'keywords' must not be empty.")
    if len(keywords) > _MAX_KEYWORDS:
        raise ToolError(f"Error: at most {_MAX_KEYWORDS} keywords per call.")
    cleaned = []
    seen = set()
    for kw in keywords:
        text = kw.text.strip()
        if not text or len(text) > 80:
            raise ToolError(
                f"Error: keyword must be 1 to 80 characters: '{kw.text}'."
            )
        match = kw.match_type.upper()
        _enum(ga_client, "KeywordMatchTypeEnum", match)
        key = (text.lower(), match)
        if key in seen:
            raise ToolError(f"Error: duplicate keyword '{text}' [{match}].")
        seen.add(key)
        cleaned.append((text, match))
    return cleaned


@ad_management_mcp.tool(annotations=_ANN)
def add_keywords_to_ad_group(
    customer_id: str | int,
    ad_group_id: str | int,
    keywords: list[Keyword],
    negative: bool = False,
    login_customer_id: str | int | None = None,
    validate_only: bool = True,
    checksum: str | None = None,
) -> str:
    """Adds keywords (or negative keywords) to an existing ad group.

    Propose & Confirm Workflow (`validate_only` and `checksum`):
    1. Call with `validate_only=True` (the default). The tool returns `change_items` and a `checksum` without changing anything.
    2. Present the `change_items` to the user and wait for explicit approval.
    3. Only after confirmation, call again with `validate_only=False`, the exact same parameters and the returned `checksum`.

    Args:
        customer_id: Google Ads Customer ID.
        ad_group_id: The ad group ID.
        keywords: Keywords with text and match_type (EXACT, PHRASE or BROAD), max 200 per call.
        negative: True to add them as negative keywords. Default False.
        login_customer_id: Optional manager customer ID.
        validate_only: If True (default), validates and proposes only.
        checksum: Required when `validate_only=False`.
    """
    cid = _id("customer_id", customer_id)
    ag_id = _id("ad_group_id", ad_group_id)
    ga_client = utils.get_googleads_client(login_customer_id=login_customer_id)
    row = _read_ad_group(ga_client, cid, ag_id)
    cleaned = _keyword_ops(ga_client, keywords)

    ops = []
    for text, match in cleaned:
        op = ga_client.get_type("MutateOperation")
        crit = op.ad_group_criterion_operation.create
        crit.ad_group = f"customers/{cid}/adGroups/{ag_id}"
        crit.status = ga_client.enums.AdGroupCriterionStatusEnum.ENABLED
        crit.negative = negative
        crit.keyword.text = text
        crit.keyword.match_type = ga_client.enums.KeywordMatchTypeEnum[match]
        ops.append(op)
    kind = "Negative keyword" if negative else "Keyword"
    items = pac.build_change_items(
        "CREATE",
        f"{kind}s in ad group",
        f"{row.ad_group.name} (ID {ag_id}) in {row.campaign.name}",
        {"keywords": [f"{t} [{m}]" for t, m in cleaned]},
    )
    return _mutate(
        ga_client=ga_client,
        cid=cid,
        operations=ops,
        items=items,
        validate_only=validate_only,
        checksum=checksum,
        done_message=f"Added {len(ops)} {kind.lower()}(s) to ad group {ag_id}.",
        error_prefix="Failed to add keywords",
    )


@ad_management_mcp.tool(annotations=_ANN)
def add_campaign_negative_keywords(
    customer_id: str | int,
    campaign_id: str | int,
    keywords: list[Keyword],
    login_customer_id: str | int | None = None,
    validate_only: bool = True,
    checksum: str | None = None,
) -> str:
    """Adds negative keywords at campaign level to an existing campaign.

    Propose & Confirm Workflow (`validate_only` and `checksum`):
    1. Call with `validate_only=True` (the default). The tool returns `change_items` and a `checksum` without changing anything.
    2. Present the `change_items` to the user and wait for explicit approval.
    3. Only after confirmation, call again with `validate_only=False`, the exact same parameters and the returned `checksum`.

    Args:
        customer_id: Google Ads Customer ID.
        campaign_id: The campaign ID.
        keywords: Negative keywords with text and match_type (EXACT, PHRASE or BROAD), max 200 per call.
        login_customer_id: Optional manager customer ID.
        validate_only: If True (default), validates and proposes only.
        checksum: Required when `validate_only=False`.
    """
    cid = _id("customer_id", customer_id)
    camp_id = _id("campaign_id", campaign_id)
    ga_client = utils.get_googleads_client(login_customer_id=login_customer_id)
    row = _first_row(
        ga_client,
        cid,
        "SELECT campaign.id, campaign.name, campaign.status FROM campaign "
        f"WHERE campaign.id = {camp_id}",
    )
    if row is None:
        raise ToolError(f"Error: Campaign {camp_id} not found.")
    if row.campaign.status.name == "REMOVED":
        raise ToolError(f"Error: Campaign {camp_id} is removed.")
    cleaned = _keyword_ops(ga_client, keywords)

    ops = []
    for text, match in cleaned:
        op = ga_client.get_type("MutateOperation")
        crit = op.campaign_criterion_operation.create
        crit.campaign = f"customers/{cid}/campaigns/{camp_id}"
        crit.negative = True
        crit.keyword.text = text
        crit.keyword.match_type = ga_client.enums.KeywordMatchTypeEnum[match]
        ops.append(op)
    items = pac.build_change_items(
        "CREATE",
        "Campaign negative keywords",
        f"{row.campaign.name} (ID {camp_id})",
        {"keywords": [f"{t} [{m}]" for t, m in cleaned]},
    )
    return _mutate(
        ga_client=ga_client,
        cid=cid,
        operations=ops,
        items=items,
        validate_only=validate_only,
        checksum=checksum,
        done_message=(
            f"Added {len(ops)} negative keyword(s) to campaign {camp_id}."
        ),
        error_prefix="Failed to add negative keywords",
    )


@ad_management_mcp.tool(annotations=_ANN)
def create_responsive_search_ad(
    customer_id: str | int,
    ad_group_id: str | int,
    ad: ResponsiveSearchAd,
    login_customer_id: str | int | None = None,
    validate_only: bool = True,
    checksum: str | None = None,
) -> str:
    """Creates a responsive search ad (PAUSED) in an existing Search ad group.

    Propose & Confirm Workflow (`validate_only` and `checksum`):
    1. Call with `validate_only=True` (the default). The tool returns `change_items` and a `checksum` without changing anything.
    2. Present the `change_items` to the user and wait for explicit approval.
    3. Only after confirmation, call again with `validate_only=False`, the exact same parameters and the returned `checksum`.

    Args:
        customer_id: Google Ads Customer ID.
        ad_group_id: The Search ad group ID.
        ad: final_url, 3-15 headlines (max 30 chars), 2-4 descriptions (max 90 chars), optional path1/path2 (max 15 chars).
        login_customer_id: Optional manager customer ID.
        validate_only: If True (default), validates and proposes only.
        checksum: Required when `validate_only=False`.
    """
    cid = _id("customer_id", customer_id)
    ag_id = _id("ad_group_id", ad_group_id)
    ga_client = utils.get_googleads_client(login_customer_id=login_customer_id)
    row = _read_ad_group(ga_client, cid, ag_id)
    if row.ad_group.type_.name != "SEARCH_STANDARD":
        raise ToolError(
            f"Error: ad group {ag_id} is {row.ad_group.type_.name}; this tool "
            "only creates responsive search ads in SEARCH_STANDARD ad groups."
        )
    headlines = _check_text_list("headlines", ad.headlines, 3, 15, 30)
    descriptions = _check_text_list("descriptions", ad.descriptions, 2, 4, 90)
    url = _check_url(ad.final_url)
    for path in (ad.path1, ad.path2):
        if path and len(path) > 15:
            raise ToolError("Error: path1/path2 must be at most 15 characters.")

    op = ga_client.get_type("MutateOperation")
    aga = op.ad_group_ad_operation.create
    aga.ad_group = f"customers/{cid}/adGroups/{ag_id}"
    aga.status = ga_client.enums.AdGroupAdStatusEnum.PAUSED
    aga.ad.final_urls.append(url)
    for h in headlines:
        aga.ad.responsive_search_ad.headlines.append(_ad_text(ga_client, h))
    for d in descriptions:
        aga.ad.responsive_search_ad.descriptions.append(_ad_text(ga_client, d))
    if ad.path1:
        aga.ad.responsive_search_ad.path1 = ad.path1
    if ad.path2:
        aga.ad.responsive_search_ad.path2 = ad.path2
    items = pac.build_change_items(
        "CREATE",
        "Responsive search ad (PAUSED)",
        f"{row.ad_group.name} (ID {ag_id}) in {row.campaign.name}",
        {
            "final URL": url,
            "headlines": headlines,
            "descriptions": descriptions,
            "paths": "/".join(p for p in (ad.path1, ad.path2) if p) or None,
        },
    )
    return _mutate(
        ga_client=ga_client,
        cid=cid,
        operations=[op],
        items=items,
        validate_only=validate_only,
        checksum=checksum,
        done_message=(
            f"Created a PAUSED responsive search ad in ad group {ag_id}. "
            "Enable it with set_ad_status after review."
        ),
        error_prefix="Failed to create ad",
    )


def _status_tool(
    *,
    ga_client,
    cid: str,
    op_field: str,
    resource_name: str,
    label: str,
    readable: str,
    original: str,
    new: str,
    validate_only: bool,
    checksum: str | None,
) -> str:
    if original == new:
        raise ToolError(f"Error: {label} is already {new}.")
    op = ga_client.get_type("MutateOperation")
    operation = getattr(op, op_field)
    operation.update.resource_name = resource_name
    operation.update.status = _enum_for(ga_client, op_field, new)
    operation.update_mask.paths.append("status")
    items = pac.build_change_items(
        "UPDATE",
        f"{label} status",
        readable,
        {"Status": new},
        {"Status": original},
    )
    return _mutate(
        ga_client=ga_client,
        cid=cid,
        operations=[op],
        items=items,
        validate_only=validate_only,
        checksum=checksum,
        done_message=f"{label} {readable} set to {new}.",
        error_prefix=f"Failed to update {label.lower()} status",
    )


def _enum_for(ga_client, op_field: str, value: str):
    name = {
        "ad_group_operation": "AdGroupStatusEnum",
        "ad_group_ad_operation": "AdGroupAdStatusEnum",
        "ad_group_criterion_operation": "AdGroupCriterionStatusEnum",
    }[op_field]
    return getattr(ga_client.enums, name)[value]


@ad_management_mcp.tool(annotations=_ANN)
def set_ad_group_status(
    customer_id: str | int,
    ad_group_id: str | int,
    status: Status,
    login_customer_id: str | int | None = None,
    validate_only: bool = True,
    checksum: str | None = None,
) -> str:
    """Pauses or enables an ad group (cannot remove it).

    Propose & Confirm Workflow (`validate_only` and `checksum`):
    1. Call with `validate_only=True` (the default). The tool returns `change_items` and a `checksum` without changing anything.
    2. Present the `change_items` to the user and wait for explicit approval.
    3. Only after confirmation, call again with `validate_only=False`, the exact same parameters and the returned `checksum`.

    Args:
        customer_id: Google Ads Customer ID.
        ad_group_id: The ad group ID.
        status: ENABLED or PAUSED.
        login_customer_id: Optional manager customer ID.
        validate_only: If True (default), validates and proposes only.
        checksum: Required when `validate_only=False`.
    """
    cid = _id("customer_id", customer_id)
    ag_id = _id("ad_group_id", ad_group_id)
    new = _status_value(status)
    ga_client = utils.get_googleads_client(login_customer_id=login_customer_id)
    row = _read_ad_group(ga_client, cid, ag_id)
    return _status_tool(
        ga_client=ga_client,
        cid=cid,
        op_field="ad_group_operation",
        resource_name=f"customers/{cid}/adGroups/{ag_id}",
        label="Ad group",
        readable=f"{row.ad_group.name} (ID {ag_id})",
        original=row.ad_group.status.name,
        new=new,
        validate_only=validate_only,
        checksum=checksum,
    )


@ad_management_mcp.tool(annotations=_ANN)
def set_ad_status(
    customer_id: str | int,
    ad_group_id: str | int,
    ad_id: str | int,
    status: Status,
    login_customer_id: str | int | None = None,
    validate_only: bool = True,
    checksum: str | None = None,
) -> str:
    """Pauses or enables an ad (cannot remove it).

    Propose & Confirm Workflow (`validate_only` and `checksum`):
    1. Call with `validate_only=True` (the default). The tool returns `change_items` and a `checksum` without changing anything.
    2. Present the `change_items` to the user and wait for explicit approval.
    3. Only after confirmation, call again with `validate_only=False`, the exact same parameters and the returned `checksum`.

    Args:
        customer_id: Google Ads Customer ID.
        ad_group_id: The ad group ID that contains the ad.
        ad_id: The ad ID.
        status: ENABLED or PAUSED.
        login_customer_id: Optional manager customer ID.
        validate_only: If True (default), validates and proposes only.
        checksum: Required when `validate_only=False`.
    """
    cid = _id("customer_id", customer_id)
    ag_id = _id("ad_group_id", ad_group_id)
    ad_id_clean = _id("ad_id", ad_id)
    new = _status_value(status)
    ga_client = utils.get_googleads_client(login_customer_id=login_customer_id)
    row = _first_row(
        ga_client,
        cid,
        "SELECT ad_group_ad.ad.id, ad_group_ad.status, ad_group.name "
        "FROM ad_group_ad "
        f"WHERE ad_group.id = {ag_id} AND ad_group_ad.ad.id = {ad_id_clean}",
    )
    if row is None:
        raise ToolError(f"Error: Ad {ad_id_clean} not found in ad group {ag_id}.")
    if row.ad_group_ad.status.name == "REMOVED":
        raise ToolError(f"Error: Ad {ad_id_clean} is removed.")
    return _status_tool(
        ga_client=ga_client,
        cid=cid,
        op_field="ad_group_ad_operation",
        resource_name=f"customers/{cid}/adGroupAds/{ag_id}~{ad_id_clean}",
        label="Ad",
        readable=f"ID {ad_id_clean} in {row.ad_group.name}",
        original=row.ad_group_ad.status.name,
        new=new,
        validate_only=validate_only,
        checksum=checksum,
    )


@ad_management_mcp.tool(annotations=_ANN)
def set_keyword_status(
    customer_id: str | int,
    ad_group_id: str | int,
    criterion_id: str | int,
    status: Status,
    login_customer_id: str | int | None = None,
    validate_only: bool = True,
    checksum: str | None = None,
) -> str:
    """Pauses or enables a keyword in an ad group (cannot remove it).

    Propose & Confirm Workflow (`validate_only` and `checksum`):
    1. Call with `validate_only=True` (the default). The tool returns `change_items` and a `checksum` without changing anything.
    2. Present the `change_items` to the user and wait for explicit approval.
    3. Only after confirmation, call again with `validate_only=False`, the exact same parameters and the returned `checksum`.

    Args:
        customer_id: Google Ads Customer ID.
        ad_group_id: The ad group ID that contains the keyword.
        criterion_id: The keyword's criterion ID (from the search tool, `ad_group_criterion.criterion_id`).
        status: ENABLED or PAUSED.
        login_customer_id: Optional manager customer ID.
        validate_only: If True (default), validates and proposes only.
        checksum: Required when `validate_only=False`.
    """
    cid = _id("customer_id", customer_id)
    ag_id = _id("ad_group_id", ad_group_id)
    crit_id = _id("criterion_id", criterion_id)
    new = _status_value(status)
    ga_client = utils.get_googleads_client(login_customer_id=login_customer_id)
    row = _first_row(
        ga_client,
        cid,
        "SELECT ad_group_criterion.criterion_id, ad_group_criterion.status, "
        "ad_group_criterion.keyword.text, ad_group_criterion.keyword.match_type, "
        "ad_group_criterion.negative FROM ad_group_criterion "
        f"WHERE ad_group.id = {ag_id} AND ad_group_criterion.criterion_id = {crit_id} "
        "AND ad_group_criterion.type = KEYWORD",
    )
    if row is None:
        raise ToolError(
            f"Error: Keyword {crit_id} not found in ad group {ag_id}."
        )
    crit = row.ad_group_criterion
    if crit.status.name == "REMOVED":
        raise ToolError(f"Error: Keyword {crit_id} is removed.")
    return _status_tool(
        ga_client=ga_client,
        cid=cid,
        op_field="ad_group_criterion_operation",
        resource_name=f"customers/{cid}/adGroupCriteria/{ag_id}~{crit_id}",
        label="Keyword",
        readable=f"{crit.keyword.text} [{crit.keyword.match_type.name}] (ID {crit_id})",
        original=crit.status.name,
        new=new,
        validate_only=validate_only,
        checksum=checksum,
    )
