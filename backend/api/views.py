
import json
from django.http import HttpRequest, JsonResponse, StreamingHttpResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from django.shortcuts import render
from rest_framework.decorators import api_view
from rest_framework.response import Response
import yfinance as yf
import plotly.graph_objs as go
from plotly.offline import plot
from datetime import datetime, timedelta
from .models import StockQuote
import numpy as np
import pandas as pd
from .ticker_db import TickerDB
from .researcher import deep_research_stream
import queue
import threading
import traceback


ticker_db = TickerDB()

@csrf_exempt
@require_POST
def research(request: HttpRequest):
    try:
        payload = json.loads(request.body.decode("utf-8") or "{}")
    except json.JSONDecodeError:
        payload = request.POST

    query = (payload.get("query") or "").strip()
    if not query:
        return JsonResponse({"error": "Query parameter is required."}, status=400)

    event_q: queue.Queue = queue.Queue()
    stop_event = threading.Event()

    def worker():
        try:
            for event in deep_research_stream(query):
                if stop_event.is_set():
                    break
                event_q.put(("event", event))
        except BaseException as exc:
            traceback.print_exc()
            event_q.put(("error", f"{type(exc).__name__}: {exc}"))
        finally:
            event_q.put(("eof", None))

    threading.Thread(target=worker, daemon=True).start()

    def event_stream():
        # Flush headers + initial status immediately so the browser doesn't wait on TTFB
        yield f"data: {json.dumps({'type': 'status', 'message': 'Connected — initializing model and tools...'})}\n\n"
        try:
            while True:
                try:
                    kind, data = event_q.get(timeout=5.0)
                except queue.Empty:
                    # SSE comment line: ignored by data parser, keeps TCP/HTTP stream alive
                    yield ": ping\n\n"
                    continue

                if kind == "event":
                    yield f"data: {json.dumps(data, default=str)}\n\n"
                elif kind == "error":
                    yield f"data: {json.dumps({'type': 'error', 'message': data})}\n\n"
                    break
                elif kind == "eof":
                    break
        except GeneratorExit:
            print("[SSE] Browser closed connection.")
            stop_event.set()
            raise

    response = StreamingHttpResponse(
        event_stream(),
        content_type="text/event-stream; charset=utf-8",
    )
    response["Cache-Control"] = "no-cache, no-transform"
    response["X-Accel-Buffering"] = "no"
    return response


def calculate_rsi(data, period=14):
   
    close_prices = np.array( data)
    deltas =  np.diff(close_prices)
    gains = np.where(deltas > 0, deltas, 0)
    losses = np.where(deltas < 0, -deltas, 0)

    avg_gain = np.empty_like(close_prices)
    avg_loss = np.empty_like(close_prices)

    avg_gain[:period] = 0
    avg_loss[:period] = 0

    # First average gain/loss are simple means
    avg_gain[period] = gains[:period].mean()
    avg_loss[period] = losses[:period].mean()   
    
    # Calculate smoothed average gain/loss
    for i in range(period + 1, len(close_prices)):
        avg_gain[i] = (avg_gain[i-1] * (period - 1) + gains[i-1]) / period
        avg_loss[i] = (avg_loss[i-1] * (period - 1) + losses[i-1]) / period
    
    rs = avg_gain / avg_loss
    rsi = 100 - (100 / (1 + rs))
    rsi[:period] =0

    rsi_colors = ['green' if r < 30 else 'red' if r > 70 else 'black' for r in rsi]
    return rsi, rsi_colors


def create_bars(open, close):
    close_prices = np.array( close)
    open_prices = np.array( open)
    diffs = np.diff(close_prices)
    lengths = list(np.abs(diffs))
    colors = ['green' if d > 0 else 'red' for d in diffs]
    start_point = [c if c> o else o for c, o in zip(close,open)]
    return start_point, lengths, colors


@api_view(['POST'])
def candle_stick_data(request):
    queryset=get_query_start_end(request)
    if queryset is None: 
        return Response({'error': 'No data found'}, status=404)
    # Format the response with dates and prices
    response_data = {
        'dates_str': queryset['date'].tolist(),
        'open_prices': queryset['open'].tolist(),
        'close_prices': queryset['close'].tolist(),
        'high_prices': queryset['high'].tolist(),
        'prices_low': queryset['low'].tolist(),
    }

    return Response(response_data)

@api_view(['POST'])
def rsi_plot(request):    


    ticker = request.data.get("ticker", "AAPL")
    start = request.data.get("start")
    end = request.data.get("end")
    rsi_period = request.data.get("rsi_period")
    print("ticker",ticker)
    rsi_period_pad=rsi_period*3
    if not end:
        end = datetime.today().strftime('%Y-%m-%d')
    if not start:
        start = (datetime.strptime(end, '%Y-%m-%d') - timedelta(days=365)).strftime('%Y-%m-%d')

    start_padded=(datetime.strptime(start, '%Y-%m-%d') -timedelta(days=rsi_period_pad)).strftime('%Y-%m-%d')

    # Download data
    # data = yf.download(ticker, start=start, end=end)

    queryset=ticker_db.get_ticker_range(ticker, start_padded, end)
    if not len(queryset): 
        return Response({'error': 'No data found'}, status=404)

    # data = queryset.values('date', 'open', 'high', 'low', 'close', 'volume')
    if not len(queryset):
        return Response({'error': 'No data found'}, status=404)
    queryset = pd.DataFrame(queryset)
    # data = queryset.values('date', 'open', 'high', 'low', 'close', 'volume')
    # Format the response with dates and prices
    dates_str =queryset['date'].tolist()
    idx_start_date =None
    for i in range(rsi_period_pad):

        try:
            idx_start_date = dates_str.index(start)
        except:
            start = (datetime.strptime(start, '%Y-%m-%d') + timedelta(days=1)).strftime('%Y-%m-%d')

        if idx_start_date is not None:
            break

    if idx_start_date is None or idx_start_date < rsi_period:
        Response(status=501, context="please try another date, market seemed closed over to long a period. Could no sufficiently pad the date period")
    prices_close = queryset['close'].tolist()

    rsi_data, rsi_colors = calculate_rsi(prices_close,rsi_period)
    # prices_close=prices_close[rsi_period:]
    # prices_open=prices_open[rsi_period:]
    rsi_data=rsi_data[idx_start_date:]
    dates_str=dates_str[idx_start_date:]
    
    response_data = {
        'rsi':rsi_data,
        'rsi_dates':dates_str,
        'rsi_colors':rsi_colors,
    }

    return Response(response_data)

def get_query_start_end(request):
    ticker = request.data.get("ticker", "AAPL")
    start = request.data.get("start")
    end = request.data.get("end")
    print("ticker",ticker)
    if not end:
        end = datetime.today().strftime('%Y-%m-%d')
    if not start:
        start = (datetime.strptime(end, '%Y-%m-%d') - timedelta(days=365)).strftime('%Y-%m-%d')

    # Download data
    # data = yf.download(ticker, start=start, end=end)
    queryset = ticker_db.get_ticker_range(ticker,start, end)
    
    if not len(queryset): 
        return None
    
    return pd.DataFrame(queryset)


@api_view(['POST'])
def stock_plot(request):    
   
    queryset=get_query_start_end(request)
    if queryset is None: 
        return Response({'error': 'No data found'}, status=404)

    # data = queryset.values('date', 'open', 'high', 'low', 'close', 'volume')
    rsi_period = 14
    if not len(queryset):
        return Response({'error': 'No data found'}, status=404)
    # Format the response with dates and prices
    dates_str =queryset['date'].tolist()
    prices_close = queryset['close'].tolist()
    prices_open = queryset['open'].tolist()
   
    start_point, lengths, colors=create_bars(prices_open, prices_close)
   
    
    response_data = {
        'dates': dates_str,
        # 'rsi':rsi_data,
        'rsi_dates':dates_str[rsi_period:],
        'prices_close':prices_close,
        'bar_start':start_point, 
        'bar_lengths':lengths, 
        'bar_colors':colors
    }

    return Response(response_data)
