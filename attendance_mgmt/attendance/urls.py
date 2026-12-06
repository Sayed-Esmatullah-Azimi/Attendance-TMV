from django.urls import path
from . import views

urlpatterns = [
    path("", views.index, name='index'),
    path("fetch-attendance/<int:device_id>", views.device_details, name="device_details"),
    path("connect/", views.connect, name="connect"),
    path("check-connection/", views.check_connection, name="check_connection"),
    path("fetch-attendance/", views.fetch_attendance, name="fetch_attendance"),
]
