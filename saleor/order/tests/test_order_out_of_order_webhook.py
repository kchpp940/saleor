import datetime
from decimal import Decimal

import pytest
from django.utils import timezone

from saleor.graphql.core.utils import to_global_id_or_none
from saleor.graphql.order.enums import OrderAuthorizeStatusEnum, OrderChargeStatusEnum
from saleor.graphql.tests.utils import get_graphql_content
from saleor.order import OrderAuthorizeStatus, OrderChargeStatus
from saleor.order.utils import updates_amounts_for_order
from saleor.payment import TransactionEventType
from saleor.payment.transaction_item_calculations import recalculate_transaction_amounts


ORDER_QUERY = """
query Order($id: ID!) {
    order(id: $id) {
        chargeStatus
        authorizeStatus
        totalCharged {
            amount
            currency
        }
        totalRefunded {
            amount
            currency
        }
        totalAuthorized {
            amount
            currency
        }
        transactions {
            id
            chargedAmount {
                amount
                currency
            }
            authorizedAmount {
                amount
                currency
            }
            refundedAmount {
                amount
                currency
            }
            canceledAmount {
                amount
                currency
            }
        }
    }
}
"""


def _create_transaction_events(transaction, events):
    """Create transaction events with specific created_at times.
    """
    transaction_events = []
    for psp_reference, event_type, amount in events:
        transaction_event = transaction.events.create(
            psp_reference=psp_reference,
            type=event_type,
            amount_value=amount,
            currency=transaction.currency,
            include_in_calculations=True,
        )
        transaction_events.append(transaction_event)
    return transaction_events


def test_out_of_order_refund_before_charge_full_chain(
    fulfilled_order,
    transaction_item_generator,
    staff_api_client,
    permission_group_manage_orders,
):
    """Test the complete chain: out-of-order webhook (REFUND before CHARGE).

    Full chain:
    1. Create TransactionEvents (simulating webhooks arriving out of order)
    2. recalculate_transaction_amounts
    3. updates_amounts_for_order
    4. GraphQL query verification
    """
    order = fulfilled_order
    order_total = order.total_gross_amount

    authorize_value = order_total
    charge_value = order_total
    refund_value = Decimal("30.00")

    transaction = transaction_item_generator(order_id=order.pk)

    events = [
        ("refund-1", TransactionEventType.REFUND_SUCCESS, refund_value),
        ("charge-1", TransactionEventType.CHARGE_SUCCESS, charge_value),
        ("auth-1", TransactionEventType.AUTHORIZATION_SUCCESS, authorize_value),
    ]
    created_events = _create_transaction_events(transaction, events)

    refund_event, charge_event, auth_event = created_events
    auth_event.created_at = timezone.now() - datetime.timedelta(minutes=20)
    charge_event.created_at = timezone.now() - datetime.timedelta(minutes=10)
    refund_event.created_at = timezone.now()
    auth_event.save()
    charge_event.save()
    refund_event.save()

    recalculate_transaction_amounts(transaction)

    updates_amounts_for_order(order)

    order.refresh_from_db()

    expected_charged = charge_value - refund_value

    assert order.total_charged_amount == expected_charged
    assert order.charge_status == OrderChargeStatus.PARTIAL

    permission_group_manage_orders.user_set.add(staff_api_client.user)
    response = staff_api_client.post_graphql(
        ORDER_QUERY, variables={"id": to_global_id_or_none(order)}
    )
    content = get_graphql_content(response)
    order_data = content["data"]["order"]
    assert order_data["chargeStatus"] == OrderChargeStatusEnum.PARTIAL.name
    assert Decimal(str(order_data["totalCharged"]["amount"])) == expected_charged
    assert Decimal(str(order_data["totalRefunded"]["amount"])) == refund_value


def test_duplicate_webhook_full_chain(
    fulfilled_order,
    transaction_item_generator,
    staff_api_client,
    permission_group_manage_orders,
):
    """Test complete chain: duplicate webhook events with same PSP reference."""
    order = fulfilled_order
    order_total = order.total_gross_amount

    authorize_value = order_total
    charge_value = order_total

    transaction = transaction_item_generator(order_id=order.pk)

    events = [
        ("auth-1", TransactionEventType.AUTHORIZATION_SUCCESS, authorize_value),
        ("charge-1", TransactionEventType.CHARGE_SUCCESS, charge_value),
        ("charge-1", TransactionEventType.CHARGE_SUCCESS, charge_value),
    ]
    _create_transaction_events(transaction, events)

    recalculate_transaction_amounts(transaction)

    updates_amounts_for_order(order)

    order.refresh_from_db()

    assert order.total_charged_amount == charge_value
    assert order.total_authorized_amount == Decimal(0)
    assert order.charge_status == OrderChargeStatus.FULL
    assert order.authorize_status == OrderAuthorizeStatus.FULL

    permission_group_manage_orders.user_set.add(staff_api_client.user)
    response = staff_api_client.post_graphql(
        ORDER_QUERY, variables={"id": to_global_id_or_none(order)}
    )
    content = get_graphql_content(response)
    order_data = content["data"]["order"]
    assert order_data["chargeStatus"] == OrderChargeStatusEnum.FULL.name
    assert order_data["authorizeStatus"] == OrderAuthorizeStatusEnum.FULL.name
    assert Decimal(str(order_data["totalCharged"]["amount"])) == charge_value


def test_complex_out_of_order_scenario_full_chain(
    order_with_lines,
    transaction_item_generator,
    staff_api_client,
    permission_group_manage_orders,
):
    """Test complex out-of-order scenario with multiple transactions.

    Scenario:
    - Total order: 98.40
    - Charged: 80 + 50 = 130
    - Refunded: 30 + 20 = 50
    - Net charged: 130 - 50 = 80 < 98.40 -> PARTIAL
    - Authorized: 98.40 - 130 = -31.60 -> 0 (clamped)
    - Authorize status: PARTIAL (because 80 < 98.40)
    """
    order = order_with_lines
    order_total = order.total_gross_amount

    authorize_value = order_total
    first_charge_value = Decimal("80.00")
    second_charge_value = Decimal("50.00")
    first_refund_value = Decimal("30.00")
    second_refund_value = Decimal("20.00")

    transaction = transaction_item_generator(order_id=order.pk)

    events = [
        ("refund1-ref", TransactionEventType.REFUND_SUCCESS, first_refund_value),
        ("charge1-ref", TransactionEventType.CHARGE_SUCCESS, first_charge_value),
        ("refund2-ref", TransactionEventType.REFUND_SUCCESS, second_refund_value),
        ("charge2-ref", TransactionEventType.CHARGE_SUCCESS, second_charge_value),
        ("auth-ref", TransactionEventType.AUTHORIZATION_SUCCESS, authorize_value),
    ]
    created_events = _create_transaction_events(transaction, events)

    refund1_event, charge1_event, refund2_event, charge2_event, auth_event = created_events

    auth_event.created_at = timezone.now() - datetime.timedelta(minutes=20)
    charge1_event.created_at = timezone.now() - datetime.timedelta(minutes=15)
    charge2_event.created_at = timezone.now() - datetime.timedelta(minutes=10)
    refund1_event.created_at = timezone.now() - datetime.timedelta(minutes=5)
    refund2_event.created_at = timezone.now()
    auth_event.save()
    charge1_event.save()
    charge2_event.save()
    refund1_event.save()
    refund2_event.save()

    recalculate_transaction_amounts(transaction)

    updates_amounts_for_order(order)

    order.refresh_from_db()

    total_charged = first_charge_value + second_charge_value
    total_refunded = first_refund_value + second_refund_value
    expected_charged = total_charged - total_refunded

    assert order.total_charged_amount == expected_charged
    assert order.total_authorized_amount == Decimal(0)
    assert order.charge_status == OrderChargeStatus.PARTIAL
    assert order.authorize_status == OrderAuthorizeStatus.PARTIAL

    permission_group_manage_orders.user_set.add(staff_api_client.user)
    response = staff_api_client.post_graphql(
        ORDER_QUERY, variables={"id": to_global_id_or_none(order)}
    )
    content = get_graphql_content(response)
    order_data = content["data"]["order"]
    assert order_data["chargeStatus"] == OrderChargeStatusEnum.PARTIAL.name
    assert Decimal(str(order_data["totalCharged"]["amount"])) == expected_charged
    assert Decimal(str(order_data["totalRefunded"]["amount"])) == total_refunded
