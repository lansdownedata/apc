from django.urls import path

from . import views

urlpatterns = [
    path("", views.orders_list, name="orders_list"),
    path("<int:lead_id>/", views.order_detail, name="order_detail"),
    path("<int:lead_id>/confirm/", views.order_confirm, name="order_confirm"),
    path("<int:lead_id>/cancel/", views.order_cancel, name="order_cancel"),
    path("<int:lead_id>/refund/", views.order_refund, name="order_refund"),
    path("<int:lead_id>/cancel-refund/", views.order_cancel_refund, name="order_cancel_refund"),
    path(
        "<int:lead_id>/trips/<int:trip_id>/restore/",
        views.order_restore_trip,
        name="order_restore_trip",
    ),
    path("<int:lead_id>/retry-balance/", views.order_retry_balance, name="order_retry_balance"),
    path("<int:lead_id>/admin-intent/", views.order_admin_intent, name="order_admin_intent"),
    path("<int:lead_id>/admin-complete/", views.order_admin_complete, name="order_admin_complete"),
    path("<int:lead_id>/save-card/", views.order_save_card, name="order_save_card"),
    path("<int:lead_id>/charge-saved/", views.order_charge_saved, name="order_charge_saved"),
    path("<int:lead_id>/send-pay-link/", views.order_send_pay_link, name="order_send_pay_link"),
    path(
        "<int:lead_id>/send-terms-link/", views.order_send_terms_link, name="order_send_terms_link"
    ),
    path(
        "<int:lead_id>/bill-to-account/", views.order_bill_to_account, name="order_bill_to_account"
    ),
    path(
        "<int:lead_id>/awaiting-account/",
        views.order_awaiting_account,
        name="order_awaiting_account",
    ),
    path("<int:lead_id>/po/", views.order_set_po, name="order_set_po"),
    path("<int:lead_id>/bill-to-card/", views.order_bill_to_card, name="order_bill_to_card"),
    path("charges/<int:pk>/qbo-sync/", views.charge_qbo_sync, name="charge_qbo_sync"),
    path("receipts/<int:pk>/", views.order_receipt, name="order_receipt"),
    path("payables/<int:pk>/invoice/", views.payable_invoice, name="payable_invoice"),
    path("payables/<int:pk>/approve/", views.payable_approve, name="payable_approve"),
    path("payables/<int:pk>/paid/", views.payable_paid, name="payable_paid"),
    path("payables/<int:pk>/sync/", views.payable_sync, name="payable_sync"),
]
