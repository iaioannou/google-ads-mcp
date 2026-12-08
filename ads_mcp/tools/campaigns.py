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

"""Tools for editing existing Google Ads campaigns (bidding, budget, status).

Every tool follows the same two-step propose-and-confirm workflow as the other
mutate tools: a call with ``validate_only=True`` (the default) validates the
change against the API and returns a checksum, and only a second call with
``validate_only=False`` and that checksum commits it. The checksum covers the
current values read from the account, so if the campaign changes between the
two calls the commit is refused and must be proposed again.

None of these tools can remove or delete anything.
"""

from enum import Enum

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations

from ads_mcp import propose_and_confirm as pac
import ads_mcp.utils as utils

campaigns_mcp = FastMCP("campaigns")

_MICROS = 1_000_000
_DEFAULT_MAX_CHANGE_PCT = 50.0


class CampaignStatus(str, Enum):
    """Statuses that can be set. REMOVED is intentionally not supported."""

    ENABLED = "ENABLED"
    PAUSED = "PAUSED"


def _clean_ids(customer_id: str | int, campaign_id: str | int) -> tuple[str, str]:
    cleaned_customer_id = utils.clean_customer_id(customer_id)
    if not cleaned_customer_id:
        raise ToolError("Error: 'customer_id' must contain digits.")
    cleaned_campaign_id = utils.clean_customer_id(campaign_id)
    if not cleaned_campaign_id:
        raise ToolError("Error: 'campaign_id' must contain digits.")
    return cleaned_customer_id, cleaned_campaign_id


def _first_row(ga_client, customer_id: str, query: str):
    ga_service = utils.get_googleads_service_from_client(
        ga_client, "GoogleAdsService"
    )
    for row in ga_service.search(customer_id=customer_id, query=query):
        return row
    return None


def _read_campaign(ga_client, customer_id: str, campaign_id: str):
    query = (
        "SELECT campaign.id, campaign.name, campaign.status, "
        "campaign.bidding_strategy_type, campaign.bidding_strategy, "
        "campaign.target_cpa.target_cpa_micros, "
        "campaign.maximize_conversions.target_cpa_micros, "
        "campaign.target_roas.target_roas, "
        "campaign.maximize_conversion_value.target_roas, "
        "campaign.campaign_budget "
        f"FROM campaign WHERE campaign.id = {campaign_id}"
    )
    row = _first_row(ga_client, customer_id, query)
    if row is None:
        raise ToolError(
            f"Error: Campaign {campaign_id} was not found in customer "
            f"{customer_id}."
        )
    if row.campaign.status.name == "REMOVED":
        raise ToolError(f"Error: Campaign {campaign_id} has been removed.")
    return row.campaign


def _check_change_size(
    label: str,
    original: float,
    new: float,
    max_change_pct: float,
) -> float | None:
    """Returns the percent change, or None when there is no original value.

    Raises ToolError when the change is larger than ``max_change_pct``.
    """
    if new <= 0:
        raise ToolError(f"Error: {label} must be greater than zero.")
    if max_change_pct <= 0:
        raise ToolError("Error: 'max_change_pct' must be greater than zero.")
    if not original:
        return None
    pct = (new - original) / original * 100.0
    if abs(pct) > max_change_pct + 1e-9:
        raise ToolError(
            f"Error: {label} would change by {pct:+.1f}% (from {original:g} "
            f"to {new:g}), which is more than the allowed {max_change_pct:g}%. "
            "If this is intended, repeat the call with a larger "
            "'max_change_pct'."
        )
    return pct


def _fmt_change(original: float, new: float, pct: float | None) -> str:
    if pct is None:
        return f"{new:g} (no previous value set)"
    return f"{new:g} ({pct:+.1f}% from {original:g})"


@campaigns_mcp.tool(
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False)
)
def update_campaign_bidding(
    customer_id: str | int,
    campaign_id: str | int,
    target_cpa: float | None = None,
    target_roas: float | None = None,
    max_change_pct: float = _DEFAULT_MAX_CHANGE_PCT,
    login_customer_id: str | int | None = None,
    validate_only: bool = True,
    checksum: str | None = None,
) -> str:
    """Changes the target CPA or target ROAS of a campaign, keeping its bid strategy type.

    Works on campaigns that use their own (not portfolio) bid strategy:
    - `target_cpa` applies to TARGET_CPA and to MAXIMIZE_CONVERSIONS (the optional target CPA).
    - `target_roas` applies to TARGET_ROAS and to MAXIMIZE_CONVERSION_VALUE (the optional target ROAS).
    The strategy type itself is never switched by this tool.

    Safety: a change larger than `max_change_pct` (default 50%) compared with the current value is refused, which protects against typos such as 1100 instead of 110.

    Propose & Confirm Workflow (`validate_only` and `checksum`):
    1. Call with `validate_only=True` (the default). The tool returns `change_items` (with the old and new value) and a `checksum`, without committing anything.
    2. Present the `change_items` to the user and wait for explicit approval.
    3. Only after confirmation, call again with `validate_only=False`, the exact same parameters and the returned `checksum`.

    Args:
        customer_id: Google Ads Customer ID (digits or hyphenated).
        campaign_id: The campaign ID (digits).
        target_cpa: New target CPA in the account's currency units (for example 132.0 means 132 in account currency). Provide this or `target_roas`, not both.
        target_roas: New target ROAS as a ratio (for example 3.5 means 350%). Provide this or `target_cpa`, not both.
        max_change_pct: Largest allowed percent change versus the current value. Default 50.
        login_customer_id: Optional manager customer ID to use as the login-customer-id header.
        validate_only: If True (default), only validates and proposes. If False, commits and requires `checksum`.
        checksum: Checksum from the prior `validate_only=True` call. Required when `validate_only=False`.
    """
    cid, camp_id = _clean_ids(customer_id, campaign_id)

    if (target_cpa is None) == (target_roas is None):
        raise ToolError(
            "Error: Provide exactly one of 'target_cpa' or 'target_roas'."
        )

    ga_client = utils.get_googleads_client(login_customer_id=login_customer_id)
    campaign = _read_campaign(ga_client, cid, camp_id)

    if campaign.bidding_strategy:
        raise ToolError(
            "Error: This campaign uses a portfolio bid strategy "
            f"({campaign.bidding_strategy}). Change the portfolio strategy "
            "itself; this tool only edits campaign-level targets."
        )

    strategy = campaign.bidding_strategy_type.name
    campaign_service = utils.get_googleads_service_from_client(
        ga_client, "CampaignService"
    )
    campaign_op = ga_client.get_type("CampaignOperation")
    campaign_op.update.resource_name = f"customers/{cid}/campaigns/{camp_id}"

    if target_cpa is not None:
        if strategy not in ("TARGET_CPA", "MAXIMIZE_CONVERSIONS"):
            raise ToolError(
                f"Error: 'target_cpa' cannot be used with bid strategy "
                f"{strategy}. It applies to TARGET_CPA or MAXIMIZE_CONVERSIONS."
            )
        new_micros = int(round(target_cpa * _MICROS))
        if strategy == "TARGET_CPA":
            original_micros = campaign.target_cpa.target_cpa_micros
            campaign_op.update.target_cpa.target_cpa_micros = new_micros
            path = "target_cpa.target_cpa_micros"
        else:
            original_micros = campaign.maximize_conversions.target_cpa_micros
            campaign_op.update.maximize_conversions.target_cpa_micros = (
                new_micros
            )
            path = "maximize_conversions.target_cpa_micros"
        original = original_micros / _MICROS
        new = new_micros / _MICROS
        label = "Target CPA"
    else:
        if strategy not in ("TARGET_ROAS", "MAXIMIZE_CONVERSION_VALUE"):
            raise ToolError(
                f"Error: 'target_roas' cannot be used with bid strategy "
                f"{strategy}. It applies to TARGET_ROAS or "
                "MAXIMIZE_CONVERSION_VALUE."
            )
        new = float(target_roas)
        if strategy == "TARGET_ROAS":
            original = campaign.target_roas.target_roas
            campaign_op.update.target_roas.target_roas = new
            path = "target_roas.target_roas"
        else:
            original = campaign.maximize_conversion_value.target_roas
            campaign_op.update.maximize_conversion_value.target_roas = new
            path = "maximize_conversion_value.target_roas"
        label = "Target ROAS"

    pct = _check_change_size(label, original, new, max_change_pct)
    campaign_op.update_mask.paths.append(path)

    operation_payload = {
        "tool": "update_campaign_bidding",
        "campaign_id": camp_id,
        "strategy": strategy,
        "field": path,
        "original": original,
        "new": new,
        "max_change_pct": max_change_pct,
    }
    change_items = pac.build_change_items(
        operation="UPDATE",
        entity_readable=f"Campaign bidding ({strategy})",
        primary_key_readable=f"{campaign.name} (ID {camp_id})",
        fields={label: _fmt_change(original, new, pct)},
        original_fields={label: f"{original:g}" if original else "not set"},
    )

    request = ga_client.get_type("MutateCampaignsRequest")
    request.customer_id = cid
    request.operations.append(campaign_op)

    def _validate() -> None:
        request.validate_only = True
        campaign_service.mutate_campaigns(request=request)

    def _commit() -> str:
        request.validate_only = False
        campaign_service.mutate_campaigns(request=request)
        return (
            f"Successfully updated {label} on campaign '{campaign.name}' "
            f"(ID {camp_id}) from {original:g} to {new:g}."
        )

    return pac.propose_and_confirm(
        customer_id=cid,
        validate_only=validate_only,
        checksum=checksum,
        operation_payload=operation_payload,
        change_items=change_items,
        validate_fn=_validate,
        commit_fn=_commit,
        error_prefix="Failed to update campaign bidding",
    )


@campaigns_mcp.tool(
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False)
)
def update_campaign_budget(
    customer_id: str | int,
    campaign_id: str | int,
    daily_budget: float,
    max_change_pct: float = _DEFAULT_MAX_CHANGE_PCT,
    login_customer_id: str | int | None = None,
    validate_only: bool = True,
    checksum: str | None = None,
) -> str:
    """Changes the daily budget of a campaign.

    Campaigns that share a budget with other campaigns are refused, because changing a shared budget would change every campaign using it.

    Safety: a change larger than `max_change_pct` (default 50%) compared with the current budget is refused.

    Propose & Confirm Workflow (`validate_only` and `checksum`):
    1. Call with `validate_only=True` (the default). The tool returns `change_items` (old and new budget) and a `checksum`, without committing anything.
    2. Present the `change_items` to the user and wait for explicit approval.
    3. Only after confirmation, call again with `validate_only=False`, the exact same parameters and the returned `checksum`.

    Args:
        customer_id: Google Ads Customer ID (digits or hyphenated).
        campaign_id: The campaign ID (digits).
        daily_budget: New daily budget in the account's currency units (for example 25.0).
        max_change_pct: Largest allowed percent change versus the current budget. Default 50.
        login_customer_id: Optional manager customer ID to use as the login-customer-id header.
        validate_only: If True (default), only validates and proposes. If False, commits and requires `checksum`.
        checksum: Checksum from the prior `validate_only=True` call. Required when `validate_only=False`.
    """
    cid, camp_id = _clean_ids(customer_id, campaign_id)
    ga_client = utils.get_googleads_client(login_customer_id=login_customer_id)
    campaign = _read_campaign(ga_client, cid, camp_id)

    if not campaign.campaign_budget:
        raise ToolError("Error: This campaign has no budget resource.")

    budget_row = _first_row(
        ga_client,
        cid,
        "SELECT campaign_budget.resource_name, campaign_budget.amount_micros, "
        "campaign_budget.explicitly_shared "
        "FROM campaign_budget WHERE campaign_budget.resource_name = "
        f"'{campaign.campaign_budget}'",
    )
    if budget_row is None:
        raise ToolError("Error: The campaign's budget could not be read.")
    budget = budget_row.campaign_budget
    if budget.explicitly_shared:
        raise ToolError(
            "Error: This campaign uses a shared budget, so changing it would "
            "affect other campaigns. Change it manually in Google Ads."
        )

    new_micros = int(round(daily_budget * _MICROS))
    original = budget.amount_micros / _MICROS
    new = new_micros / _MICROS
    pct = _check_change_size(
        "Daily budget", original, new, max_change_pct
    )

    budget_service = utils.get_googleads_service_from_client(
        ga_client, "CampaignBudgetService"
    )
    budget_op = ga_client.get_type("CampaignBudgetOperation")
    budget_op.update.resource_name = budget.resource_name
    budget_op.update.amount_micros = new_micros
    budget_op.update_mask.paths.append("amount_micros")

    operation_payload = {
        "tool": "update_campaign_budget",
        "campaign_id": camp_id,
        "budget": budget.resource_name,
        "original": original,
        "new": new,
        "max_change_pct": max_change_pct,
    }
    change_items = pac.build_change_items(
        operation="UPDATE",
        entity_readable="Campaign daily budget",
        primary_key_readable=f"{campaign.name} (ID {camp_id})",
        fields={"Daily budget": _fmt_change(original, new, pct)},
        original_fields={"Daily budget": f"{original:g}"},
    )

    request = ga_client.get_type("MutateCampaignBudgetsRequest")
    request.customer_id = cid
    request.operations.append(budget_op)

    def _validate() -> None:
        request.validate_only = True
        budget_service.mutate_campaign_budgets(request=request)

    def _commit() -> str:
        request.validate_only = False
        budget_service.mutate_campaign_budgets(request=request)
        return (
            f"Successfully updated the daily budget of campaign "
            f"'{campaign.name}' (ID {camp_id}) from {original:g} to {new:g}."
        )

    return pac.propose_and_confirm(
        customer_id=cid,
        validate_only=validate_only,
        checksum=checksum,
        operation_payload=operation_payload,
        change_items=change_items,
        validate_fn=_validate,
        commit_fn=_commit,
        error_prefix="Failed to update campaign budget",
    )


@campaigns_mcp.tool(
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False)
)
def set_campaign_status(
    customer_id: str | int,
    campaign_id: str | int,
    status: CampaignStatus,
    login_customer_id: str | int | None = None,
    validate_only: bool = True,
    checksum: str | None = None,
) -> str:
    """Pauses or enables a campaign. Cannot remove a campaign.

    Enabling a campaign can start spending money, so confirm with the user before committing.

    Propose & Confirm Workflow (`validate_only` and `checksum`):
    1. Call with `validate_only=True` (the default). The tool returns `change_items` (old and new status) and a `checksum`, without committing anything.
    2. Present the `change_items` to the user and wait for explicit approval.
    3. Only after confirmation, call again with `validate_only=False`, the exact same parameters and the returned `checksum`.

    Args:
        customer_id: Google Ads Customer ID (digits or hyphenated).
        campaign_id: The campaign ID (digits).
        status: 'ENABLED' or 'PAUSED'.
        login_customer_id: Optional manager customer ID to use as the login-customer-id header.
        validate_only: If True (default), only validates and proposes. If False, commits and requires `checksum`.
        checksum: Checksum from the prior `validate_only=True` call. Required when `validate_only=False`.
    """
    cid, camp_id = _clean_ids(customer_id, campaign_id)
    status_value = (
        status.value if isinstance(status, Enum) else str(status).upper()
    )
    if status_value not in CampaignStatus.__members__:
        raise ToolError(
            f"Error: Invalid status '{status}'. Must be 'ENABLED' or 'PAUSED'."
        )

    ga_client = utils.get_googleads_client(login_customer_id=login_customer_id)
    campaign = _read_campaign(ga_client, cid, camp_id)
    original = campaign.status.name
    if original == status_value:
        raise ToolError(
            f"Error: Campaign {camp_id} is already {status_value}."
        )

    campaign_service = utils.get_googleads_service_from_client(
        ga_client, "CampaignService"
    )
    campaign_op = ga_client.get_type("CampaignOperation")
    campaign_op.update.resource_name = f"customers/{cid}/campaigns/{camp_id}"
    campaign_op.update.status = getattr(
        ga_client.enums.CampaignStatusEnum, status_value
    )
    campaign_op.update_mask.paths.append("status")

    operation_payload = {
        "tool": "set_campaign_status",
        "campaign_id": camp_id,
        "original": original,
        "new": status_value,
    }
    change_items = pac.build_change_items(
        operation="UPDATE",
        entity_readable="Campaign status",
        primary_key_readable=f"{campaign.name} (ID {camp_id})",
        fields={"Status": status_value},
        original_fields={"Status": original},
    )

    request = ga_client.get_type("MutateCampaignsRequest")
    request.customer_id = cid
    request.operations.append(campaign_op)

    def _validate() -> None:
        request.validate_only = True
        campaign_service.mutate_campaigns(request=request)

    def _commit() -> str:
        request.validate_only = False
        campaign_service.mutate_campaigns(request=request)
        return (
            f"Successfully set campaign '{campaign.name}' (ID {camp_id}) "
            f"from {original} to {status_value}."
        )

    return pac.propose_and_confirm(
        customer_id=cid,
        validate_only=validate_only,
        checksum=checksum,
        operation_payload=operation_payload,
        change_items=change_items,
        validate_fn=_validate,
        commit_fn=_commit,
        error_prefix="Failed to set campaign status",
    )
