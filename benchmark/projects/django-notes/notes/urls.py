from django.http import JsonResponse
from django.urls import path


def home(request):
    return JsonResponse({"message": "hello from django"})


urlpatterns = [path("", home)]
