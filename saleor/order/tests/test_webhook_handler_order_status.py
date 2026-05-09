import datetime
from decimal import Decimal

import graphene
import pytest
from django.utils import timezone

from saleor.graphql.core.utils import to_global_id_or_none
from saleor.graphql.order.enums import OrderAuthorizeStatusEnum, OrderChargeStatusEnum
from saleor.graphql.tests.utils import get_graphql_content
from saleor.order import OrderAuthorizeStatus, OrderChargeStatus
from saleor.payment import TransactionEventType


TRANSACTION_EVENT_REPORT_MUTATION = """
mutation TransactionEventReport(
    $id: ID
    $token: UUID
    $type: TransactionEventTypeEnum!
    $amount: PositiveDecimal!
    $pspReference: String!
    $time: DateTime
) {
    transactionEventReport(
        id: $id
        token: $token
        type: $type
        amount: $amount
        pspReference: $pspReference
        time: $time
    ) {
        alreadyProcessed
        transaction {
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
        }
        errors {
            field
            message
            code
        }
    }
}
"""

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
    }
}
"""

_EVENT_TYPE_TO_GRAPHQL_ENUM_NAME = {
    TransactionEventType.AUTHORIZATION_SUCCESS: "AUTHORIZATION_SUCCESS",
    TransactionEventType.AUTHORIZATION_FAILURE: "AUTHORIZATION_FAILURE",
    TransactionEventType.AUTHORIZATION_ADJUSTMENT: "AUTHORIZATION_ADJUSTMENT",
    TransactionEventType.AUTHORIZATION_REQUEST: "AUTHORIZATION_REQUEST",
    TransactionEventType.AUTHORIZATION_ACTION_REQUIRED: "AUTHORIZATION_ACTION_REQUIRED",
    TransactionEventType.CHARGE_ACTION_REQUIRED: "CHARGE_ACTION_REQUIRED",
    TransactionEventType.CHARGE_SUCCESS: "CHARGE_SUCCESS",
    TransactionEventType.CHARGE_FAILURE: "CHARGE_FAILURE",
    TransactionEventType.CHARGE_BACK: "CHARGE_BACK",
    TransactionEventType.CHARGE_REQUEST: "CHARGE_REQUEST",
    TransactionEventType.REFUND_SUCCESS: "REFUND_SUCCESS",
    TransactionEventType.REFUND_FAILURE: "REFUND_FAILURE",
    TransactionEventType.REFUND_REVERSE: "REFUND_REVERSE",
    TransactionEventType.REFUND_REQUEST: "REFUND_REQUEST",
    TransactionEventType.CANCEL_SUCCESS: "CANCEL_SUCCESS",
    TransactionEventType.CANCEL_FAILURE: "CANCEL_FAILURE",
    TransactionEventType.CANCEL_REQUEST: "CANCEL_REQUEST",
    TransactionEventType.INFO: "INFO",
}


def _report_event_with_permissions(
    transaction,
    event_type,
    psp_reference,
    amount,
    event_time,
    app_api_client,
    permission_manage_payments,
):
    """Report a transaction event using permissions parameter (first call only)."""
    transaction_id = graphene.Node.to_global_id("TransactionItem", transaction.token)
    enum_name = _EVENT_TYPE_TO_GRAPHQL_ENUM_NAME[event_type]
    variables = {
        "id": transaction_id,
        "type": enum_name,
        "amount": amount,
        "pspReference": psp_reference,
        "time": event_time.isoformat(),
    }
    response = app_api_client.post_graphql(
        TRANSACTION_EVENT_REPORT_MUTATION,
        variables,
        permissions=[permission_manage_payments],
    )
    content = get_graphql_content(response)
    return content["data"]["transactionEventReport"]


def _report_event_without_permissions(
    transaction,
    event_type,
    psp_reference,
    amount,
    event_time,
    app_api_client,
):
    """Report a transaction event without permissions parameter (subsequent calls)."""
    transaction_id = graphene.Node.to_global_id("TransactionItem", transaction.token)
    enum_name = _EVENT_TYPE_TO_GRAPHQL_ENUM_NAME[event_type]
    variables = {
        "id": transaction_id,
        "type": enum_name,
        "amount": amount,
        "pspReference": psp_reference,
        "time": event_time.isoformat(),
    }
    response = app_api_client.post_graphql(
        TRANSACTION_EVENT_REPORT_MUTATION,
        variables,
    )
    content = get_graphql_content(response)
    return content["data"]["transactionEventReport"]


def _get_order_status(staff_api_client, permission_group_manage_orders, order):
    """Get order status and amounts via GraphQL query."""
    permission_group_manage_orders.user_set.add(staff_api_client.user)
    response = staff_api_client.post_graphql(
        ORDER_QUERY, variables={"id": to_global_id_or_none(order)}
    )
    content = get_graphql_content(response)
    return content["data"]["order"]


def test_duplicate_charge_webhook_via_mutation(
    fulfilled_order,
    transaction_item_generator,
    app_api_client,
    permission_manage_payments,
    staff_api_client,
    permission_group_manage_orders,
):
    """Test duplicate charge webhook via real transactionEventReport mutation.

    Full chain:
    1. Create transaction
    2. Report AUTHORIZATION_SUCCESS via mutation
    3. Report CHARGE_SUCCESS via mutation
    4. Report CHARGE_SUCCESS again with same PSP reference (duplicate)
    5. Verify order status and amounts via GraphQL query
    """
    order = fulfilled_order
    order_total = order.total_gross_amount

    transaction = transaction_item_generator(order_id=order.pk, app=app_api_client.app)

    event_time = timezone.now()

    result = _report_event_with_permissions(
        transaction,
        TransactionEventType.AUTHORIZATION_SUCCESS,
        "auth-1",
        order_total,
        event_time,
        app_api_client,
        permission_manage_payments,
    )
    assert result["alreadyProcessed"] is False
    assert result["errors"] == []

    result = _report_event_without_permissions(
        transaction,
        TransactionEventType.CHARGE_SUCCESS,
        "charge-1",
        order_total,
        event_time + datetime.timedelta(seconds=5),
        app_api_client,
    )
    assert result["alreadyProcessed"] is False
    assert result["errors"] == []

    result = _report_event_without_permissions(
        transaction,
        TransactionEventType.CHARGE_SUCCESS,
        "charge-1",
        order_total,
        event_time + datetime.timedelta(seconds=10),
        app_api_client,
    )
    assert result["alreadyProcessed"] is True
    assert result["errors"] == []

    order.refresh_from_db()
    assert order.total_charged_amount == order_total
    assert order.total_authorized_amount == Decimal(0)
    assert order.charge_status == OrderChargeStatus.FULL
    assert order.authorize_status == OrderAuthorizeStatus.FULL

    order_data = _get_order_status(
        staff_api_client, permission_group_manage_orders, order
    )
    assert order_data["chargeStatus"] == OrderChargeStatusEnum.FULL.name
    assert order_data["authorizeStatus"] == OrderAuthorizeStatusEnum.FULL.name
    assert Decimal(str(order_data["totalCharged"]["amount"])) == order_total


def test_out_of_order_refund_before_charge_via_mutation(
    fulfilled_order,
    transaction_item_generator,
    app_api_client,
    permission_manage_payments,
    staff_api_client,
    permission_group_manage_orders,
):
    """Test out-of-order webhook (REFUND before CHARGE) via real mutation.

    Full chain:
    1. Create transaction
    2. Report REFUND_SUCCESS first (no charge yet)
    3. Report CHARGE_SUCCESS
    4. Report AUTHORIZATION_SUCCESS
    5. Verify order status and amounts via GraphQL query
    """
    order = fulfilled_order
    order_total = order.total_gross_amount
    refund_value = Decimal("30.00")

    transaction = transaction_item_generator(order_id=order.pk, app=app_api_client.app)

    event_time = timezone.now()

    result = _report_event_with_permissions(
        transaction,
        TransactionEventType.REFUND_SUCCESS,
        "refund-1",
        refund_value,
        event_time + datetime.timedelta(seconds=15),
        app_api_client,
        permission_manage_payments,
    )
    assert result["alreadyProcessed"] is False
    assert result["errors"] == []

    result = _report_event_without_permissions(
        transaction,
        TransactionEventType.CHARGE_SUCCESS,
        "charge-1",
        order_total,
        event_time + datetime.timedelta(seconds=10),
        app_api_client,
    )
    assert result["alreadyProcessed"] is False
    assert result["errors"] == []

    result = _report_event_without_permissions(
        transaction,
        TransactionEventType.AUTHORIZATION_SUCCESS,
        "auth-1",
        order_total,
        event_time + datetime.timedelta(seconds=5),
        app_api_client,
    )
    assert result["alreadyProcessed"] is False
    assert result["errors"] == []

    order.refresh_from_db()
    expected_charged = order_total - refund_value
    assert order.total_charged_amount == expected_charged
    assert order.charge_status == OrderChargeStatus.PARTIAL

    order_data = _get_order_status(
        staff_api_client, permission_group_manage_orders, order
    )
    assert order_data["chargeStatus"] == OrderChargeStatusEnum.PARTIAL.name
    assert Decimal(str(order_data["totalCharged"]["amount"])) == expected_charged
    assert Decimal(str(order_data["totalRefunded"]["amount"])) == refund_value


def test_complex_out_of_order_via_mutation(
    order_with_lines,
    transaction_item_generator,
    app_api_client,
    permission_manage_payments,
    staff_api_client,
    permission_group_manage_orders,
):
    """Test complex out-of-order scenario via real mutation.

    Scenario:
    - Total order: 98.40
    - Events arrive in this order (via mutation):
      1. REFUND_SUCCESS 30 (time +20s)
      2. CHARGE_SUCCESS 80 (time +15s)
      3. REFUND_SUCCESS 20 (time +25s)
      4. CHARGE_SUCCESS 50 (time +10s)
      5. AUTHORIZATION_SUCCESS 98.40 (time +5s)
    """
    order = order_with_lines
    order_total = order.total_gross_amount

    first_charge = Decimal("80.00")
    second_charge = Decimal("50.00")
    first_refund = Decimal("30.00")
    second_refund = Decimal("20.00")

    transaction = transaction_item_generator(order_id=order.pk, app=app_api_client.app)

    base_time = timezone.now()

    result = _report_event_with_permissions(
        transaction,
        TransactionEventType.REFUND_SUCCESS,
        "refund1",
        first_refund,
        base_time + datetime.timedelta(seconds=20),
        app_api_client,
        permission_manage_payments,
    )
    assert result["alreadyProcessed"] is False

    result = _report_event_without_permissions(
        transaction,
        TransactionEventType.CHARGE_SUCCESS,
        "charge1",
        first_charge,
        base_time + datetime.timedelta(seconds=15),
        app_api_client,
    )
    assert result["alreadyProcessed"] is False

    result = _report_event_without_permissions(
        transaction,
        TransactionEventType.REFUND_SUCCESS,
        "refund2",
        second_refund,
        base_time + datetime.timedelta(seconds=25),
        app_api_client,
    )
    assert result["alreadyProcessed"] is False

    result = _report_event_without_permissions(
        transaction,
        TransactionEventType.CHARGE_SUCCESS,
        "charge2",
        second_charge,
        base_time + datetime.timedelta(seconds=10),
        app_api_client,
    )
    assert result["alreadyProcessed"] is False

    result = _report_event_without_permissions(
        transaction,
        TransactionEventType.AUTHORIZATION_SUCCESS,
        "auth1",
        order_total,
        base_time + datetime.timedelta(seconds=5),
        app_api_client,
    )
    assert result["alreadyProcessed"] is False

    order.refresh_from_db()
    total_charged = first_charge + second_charge
    total_refunded = first_refund + second_refund
    expected_charged = total_charged - total_refunded

    assert order.total_charged_amount == expected_charged
    assert order.total_authorized_amount == Decimal(0)
    assert order.charge_status == OrderChargeStatus.PARTIAL
    assert order.authorize_status == OrderAuthorizeStatus.PARTIAL

    order_data = _get_order_status(
        staff_api_client, permission_group_manage_orders, order
    )
    assert order_data["chargeStatus"] == OrderChargeStatusEnum.PARTIAL.name
    assert order_data["authorizeStatus"] == OrderAuthorizeStatusEnum.PARTIAL.name
    assert Decimal(str(order_data["totalCharged"]["amount"])) == expected_charged
    assert Decimal(str(order_data["totalRefunded"]["amount"])) == total_refunded


def test_partial_refund_via_mutation(
    fulfilled_order,
    transaction_item_generator,
    app_api_client,
    permission_manage_payments,
    staff_api_client,
    permission_group_manage_orders,
):
    """Test partial refund via real mutation.

    Scenario:
    - Charge full amount
    - Refund 50%
    - Verify order is PARTIAL charged
    """
    order = fulfilled_order
    order_total = order.total_gross_amount
    partial_refund = order_total / 2

    transaction = transaction_item_generator(order_id=order.pk, app=app_api_client.app)

    event_time = timezone.now()

    _report_event_with_permissions(
        transaction,
        TransactionEventType.AUTHORIZATION_SUCCESS,
        "auth-1",
        order_total,
        event_time,
        app_api_client,
        permission_manage_payments,
    )

    _report_event_without_permissions(
        transaction,
        TransactionEventType.CHARGE_SUCCESS,
        "charge-1",
        order_total,
        event_time + datetime.timedelta(seconds=5),
        app_api_client,
    )

    _report_event_without_permissions(
        transaction,
        TransactionEventType.REFUND_SUCCESS,
        "refund-1",
        partial_refund,
        event_time + datetime.timedelta(seconds=10),
        app_api_client,
    )

    order.refresh_from_db()
    expected_charged = order_total - partial_refund

    assert order.total_charged_amount == expected_charged
    assert order.charge_status == OrderChargeStatus.PARTIAL

    order_data = _get_order_status(
        staff_api_client, permission_group_manage_orders, order
    )
    assert order_data["chargeStatus"] == OrderChargeStatusEnum.PARTIAL.name
    assert Decimal(str(order_data["totalCharged"]["amount"])) == expected_charged
    assert Decimal(str(order_data["totalRefunded"]["amount"])) == partial_refund


def test_full_refund_via_mutation(
    fulfilled_order,
    transaction_item_generator,
    app_api_client,
    permission_manage_payments,
    staff_api_client,
    permission_group_manage_orders,
):
    """Test full refund via real mutation.

    Scenario:
    - Charge full amount
    - Refund full amount
    - Verify order is NONE charged
    """
    order = fulfilled_order
    order_total = order.total_gross_amount

    transaction = transaction_item_generator(order_id=order.pk, app=app_api_client.app)

    event_time = timezone.now()

    _report_event_with_permissions(
        transaction,
        TransactionEventType.AUTHORIZATION_SUCCESS,
        "auth-1",
        order_total,
        event_time,
        app_api_client,
        permission_manage_payments,
    )

    _report_event_without_permissions(
        transaction,
        TransactionEventType.CHARGE_SUCCESS,
        "charge-1",
        order_total,
        event_time + datetime.timedelta(seconds=5),
        app_api_client,
    )

    _report_event_without_permissions(
        transaction,
        TransactionEventType.REFUND_SUCCESS,
        "refund-1",
        order_total,
        event_time + datetime.timedelta(seconds=10),
        app_api_client,
    )

    order.refresh_from_db()

    assert order.total_charged_amount == Decimal(0)
    assert order.charge_status == OrderChargeStatus.NONE

    order_data = _get_order_status(
        staff_api_client, permission_group_manage_orders, order
    )
    assert order_data["chargeStatus"] == OrderChargeStatusEnum.NONE.name
    assert Decimal(str(order_data["totalCharged"]["amount"])) == Decimal(0)
    assert Decimal(str(order_data["totalRefunded"]["amount"])) == order_total


def test_cancel_before_authorization_via_mutation(
    fulfilled_order,
    transaction_item_generator,
    app_api_client,
    permission_manage_payments,
    staff_api_client,
    permission_group_manage_orders,
):
    """Test cancel webhook arriving before authorization via mutation.

    Scenario:
    - CANCEL arrives first
    - Then AUTHORIZATION
    - Verify final authorized amount is 0 (because cancel amount is same as auth)
    """
    order = fulfilled_order
    order_total = order.total_gross_amount

    transaction = transaction_item_generator(order_id=order.pk, app=app_api_client.app)

    event_time = timezone.now()

    _report_event_with_permissions(
        transaction,
        TransactionEventType.CANCEL_SUCCESS,
        "cancel-1",
        order_total,
        event_time + datetime.timedelta(seconds=10),
        app_api_client,
        permission_manage_payments,
    )

    _report_event_without_permissions(
        transaction,
        TransactionEventType.AUTHORIZATION_SUCCESS,
        "auth-1",
        order_total,
        event_time,
        app_api_client,
    )

    order.refresh_from_db()

    assert order.total_authorized_amount == Decimal(0)
    assert order.authorize_status == OrderAuthorizeStatus.NONE

    order_data = _get_order_status(
        staff_api_client, permission_group_manage_orders, order
    )
    assert order_data["authorizeStatus"] == OrderAuthorizeStatusEnum.NONE.name
    assert Decimal(str(order_data["totalAuthorized"]["amount"])) == Decimal(0)


def test_order_status_fields_documentation(
    fulfilled_order,
    transaction_item_generator,
    app_api_client,
    permission_manage_payments,
    staff_api_client,
    permission_group_manage_orders,
):
    """Documentation test explaining key architectural findings.

    Key findings:
    1. Stripe webhook handler exists but uses old Payment model (not TransactionItem)
    2. Order model has charge_status and authorize_status (no separate payment_status)
    3. totalRefunded is NOT an Order field - it's calculated by GraphQL resolver
    4. totalRefunded aggregates TransactionItem.refunded_value (or old Payment transactions)
    5. transactionEventReport is the primary entry point for new TransactionItem system
    """
    order = fulfilled_order
    order_total = order.total_gross_amount

    transaction = transaction_item_generator(order_id=order.pk, app=app_api_client.app)

    event_time = timezone.now()

    _report_event_with_permissions(
        transaction,
        TransactionEventType.AUTHORIZATION_SUCCESS,
        "auth-doc",
        order_total,
        event_time,
        app_api_client,
        permission_manage_payments,
    )

    _report_event_without_permissions(
        transaction,
        TransactionEventType.CHARGE_SUCCESS,
        "charge-doc",
        order_total,
        event_time + datetime.timedelta(seconds=5),
        app_api_client,
    )

    _report_event_without_permissions(
        transaction,
        TransactionEventType.REFUND_SUCCESS,
        "refund-doc",
        Decimal("0"),
        event_time + datetime.timedelta(seconds=10),
        app_api_client,
    )

    order.refresh_from_db()
    transaction.refresh_from_db()

    assert hasattr(order, "charge_status")
    assert hasattr(order, "authorize_status")
    assert hasattr(order, "total_charged_amount")
    assert hasattr(order, "total_authorized_amount")
    assert not hasattr(order, "payment_status")
    assert not hasattr(order, "total_refunded_amount")

    assert order.total_charged_amount == order_total
    assert order.total_authorized_amount == Decimal(0)
    assert order.charge_status == OrderChargeStatus.FULL
    assert order.authorize_status == OrderAuthorizeStatus.FULL

    order_data = _get_order_status(
        staff_api_client, permission_group_manage_orders, order
    )
    assert order_data["chargeStatus"] == OrderChargeStatusEnum.FULL.name
    assert order_data["authorizeStatus"] == OrderAuthorizeStatusEnum.FULL.name
    assert Decimal(str(order_data["totalCharged"]["amount"])) == order_total
