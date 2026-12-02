import sqlite3
from os import path
import pandas as pd
from datetime import datetime, timedelta
import yfinance as yf

BASE_DIR = path.dirname(path.abspath(__file__))

FOUR_DAYS_SEC = 4*3600*24
class TickerDB:
# Initialize SQLite3 database
    def __init__(self):
        self.db_path = path.join(BASE_DIR, "stock_quotes.db")
        conn = sqlite3.connect(self.db_path)
        c = conn.cursor()
        c.execute('''
            CREATE TABLE IF NOT EXISTS stock_quote (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ticker TEXT NOT NULL,
                timestamp INTEGER,
                date TEXT NOT NULL,
                open REAL,
                high REAL,
                low REAL,
                close REAL,
                volume INTEGER,
                UNIQUE(ticker, date)
            )
        ''')
        
        conn.commit()
        conn.close()

    def isodate_to_timestamp(self, iso_string):
        dt = datetime.strptime(iso_string, "%Y-%m-%d")
        t_stamp= dt.timestamp()
        return int(t_stamp)
    
    def backfill_missing_weekdays(self, df, date_col='Date'):
        """
        Fills in missing weekday entries in a time series DataFrame 
        using the Forward Fill (ffill) method.
        
        Args:
            df (pd.DataFrame): The input DataFrame.
            date_col (str): The name of the date column.
            
        Returns:
            pd.DataFrame: The DataFrame with missing weekdays backfilled.
        """
        # 1. Prepare Data: Convert to datetime and set as index
        # df[date_col] = pd.to_datetime(df[date_col])
        # df = df.set_index(date_col).sort_index()

        # 2. Create a Continuous Date Range (Daily frequency 'D')
        min_date = df.index.min()
        max_date = df.index.max()
        full_date_range = pd.date_range(start=min_date, end=max_date, freq='D')

        # 3. Reindex the original DataFrame to the full date range
        df_full = df.reindex(full_date_range)

        # 4. Filter for Weekdays (Mon-Fri, where dayofweek is 0 to 4)
        # This automatically excludes all weekend dates from the final output
        is_weekday = df_full.index.dayofweek < 5
        df_weekdays = df_full[is_weekday]

        # 5. Backfill: Use the last observed value (Forward Fill)
        df_filled = df_weekdays.fillna(method='ffill')
        
        # 6. Final Formatting
        df_filled = df_filled.reset_index().rename(columns={'index': date_col})
        
        return df_filled.set_index(date_col)
    # Fetch and store quotes in SQLite3
    def get_from_yf(self,ticker, start_date, end_date):
        print('downloading from yahoo, range', start_date,end_date)
        df = yf.download(ticker, start=start_date, end=end_date)
        if df.empty:
            print(f"No data found for {ticker}")
            return

        ticker = ticker.upper()
        conn = sqlite3.connect(self.db_path)
        c = conn.cursor()
        df = self.backfill_missing_weekdays(df, date_col='Date')
        for date, row in df.iterrows():
            date_iso = date.isoformat().split('T')[0]
            c.execute('''
                INSERT OR REPLACE INTO stock_quote
                (ticker, timestamp, date, open, high, low, close, volume)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ''', (
                ticker,
                int(date.timestamp()),
                date_iso,
                row['Open'][0],
                row['High'][0],
                row['Low'][0],
                row['Close'][0],
                row['Volume'][0]
            ))
        conn.commit()
        conn.close()

    # Query data range from SQLite3
    def query_data_range(self,ticker, start=None, end=None):
        conn = sqlite3.connect(self.db_path)
        c = conn.cursor()

        query = "SELECT * FROM stock_quote WHERE ticker = ?"
        params = [ticker.upper()]
        
        # if start and end:
        #     end = self.isodate_to_timestamp(end)
        #     start = self.isodate_to_timestamp(start)
        #     query += " AND timestamp BETWEEN ? AND ?"
        #     params.append(start)
        #     params.append(end)
        if start:
            start = self.isodate_to_timestamp(start)
            query += " AND timestamp >= ?"
            params.append(start)
        if end:
            end = self.isodate_to_timestamp(end)
            query += " AND timestamp <= ?"
            params.append(end)

        c.execute(query, params)
        rows = c.fetchall()
        conn.close()

        # Convert rows to a list of dictionaries for consistency with Django ORM
        columns = ['id', 'ticker','timestamp', 'date', 'open', 'high', 'low', 'close', 'volume']
        return [dict(zip(columns, row)) for row in rows]


    #TODO check that there are no gaps in the date


    # Main logic to fetch or update data
    def get_ticker_range(self, ticker, start_date, end_date):
        # start_date = datetime.strptime(start, "%Y-%m-%d").date()
        # end_date = datetime.strptime(end, "%Y-%m-%d").date()

        queryset = self.query_data_range(ticker, start_date, end_date)

        if not queryset:
            self.get_from_yf(ticker, start_date, end_date)
            return self.query_data_range(ticker, start_date, end_date)

        start_date_from_db = queryset[0]['date']
        end_date_from_db = queryset[-1]['date']
        start_tstamp_from_db = queryset[0]['timestamp']
        end_tstamp_from_db = queryset[-1]['timestamp']

        refetch = False
        start_t_stamp = self.isodate_to_timestamp(start_date)
        delta = (start_tstamp_from_db - start_t_stamp)
        if delta > FOUR_DAYS_SEC:
            self.get_from_yf(ticker, start_date, start_date_from_db)
            refetch = True

        end_t_stamp = self.isodate_to_timestamp(end_date)
        delta = (end_t_stamp - end_tstamp_from_db)
        if delta > FOUR_DAYS_SEC:
            self.get_from_yf(ticker, end_date_from_db, end_date)
            refetch = True

        if refetch:
            return self.query_data_range(ticker, start_date, end_date)

        return queryset


if __name__ == "__main__":
    ticker = TickerDB()

    start = "2026-02-01"
    end = "2026-07-01"
    results = ticker.get_ticker_range('EQQQ.MI',start, end)
    print(results)