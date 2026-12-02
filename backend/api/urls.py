from django.urls import path
from .views import stock_plot, candle_stick_data, rsi_plot, research

urlpatterns = [
    path('stock/', stock_plot),
    path('candle_stick/', candle_stick_data),
    path('rsi_plot/', rsi_plot),
    path("research/", research),
]

