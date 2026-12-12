from django.urls import path

from . import greeter_views

urlpatterns = [
    path(
        "orders/<int:lead_id>/greeters/", greeter_views.order_greeter_add, name="order_greeter_add"
    ),
    path("greeters/<int:pk>/", greeter_views.order_greeter_update, name="order_greeter_update"),
    path(
        "greeters/<int:pk>/remove/",
        greeter_views.order_greeter_remove,
        name="order_greeter_remove",
    ),
]
