from django.urls import path

from . import views

urlpatterns = [
    path("", views.index, name="index"),
    path("<int:question_id>/", views.detail, name="detail"),
    # ex: /polls/5/results/
    path("<int:question_id>/results/", views.results, name="results"),
    # ex: /polls/5/vote/
    path("<int:question_id>/vote/", views.vote, name="vote"),
    path("connect/", views.connect, name="connect"),
    path("retry-connect-fetch/<int:device_id>/", views.retry_connect_fetch, name="retry_connect_fetch"),
]
