<script lang="ts">
  import axios from 'axios';
  import Plotly from 'plotly.js-dist-min';

  import { onDestroy } from "svelte";

  let ticker = 'QQQ';
  let rsi_period = 14;
  let start = '2025-01-01';
  let end = new Date().toISOString().split('T')[0];
  let error = '';
  let chartEl;
  let chartCandle;

  const fetchPlot = async () => {
    error = '';
    try {
      const res_candle = await axios.post('http://localhost:8000/api/candle_stick/', {
        ticker,
        start,
        end
      });

       const res_rsi = await axios.post('http://localhost:8000/api/rsi_plot/', {
        ticker,
        start,
        end,
        rsi_period
      });

      const res = await axios.post('http://localhost:8000/api/stock/', {
        ticker,
        start,
        end
      });

      const {rsi,rsi_colors,rsi_dates } = res_rsi.data;
      const { dates, prices_close, bar_start,bar_lengths,bar_colors } = res.data;
      const {dates_str, open_prices, close_prices, high_prices,prices_low} = res_candle.data;
    
      var price_plot = {
        x: dates,
        y: prices_close,
        type: 'scatter',
        mode: 'lines',
        name: ticker,
        xaxis: 'x',
        yaxis: 'y1',
         visible: true
      }


       const bar_chart = {
            type: 'bar',
            x: rsi_dates,        // Bar lengths
            y: bar_lengths,
           
            base: bar_start,       // Bar starting points
            marker: {
              color: bar_colors    // One color per bar
            },
             visible: false
          };

          
      var rsi_plot = {
        x: rsi_dates,
        y: rsi,
        type: 'scatter',
        mode: 'lines',
        name: 'rsi',
        xaxis: 'x',
        yaxis: 'y2'
        
      }

      var candlestick_plt = {
        x:dates,
        close: close_prices,
         decreasing: {line: {color: '#7F7F7F'}},
         high:high_prices,
           increasing: {line: {color: '#17BECF'}},
           line: {color: 'rgba(31,119,180,1)'},
           low:prices_low,
           open:open_prices,
            type: 'candlestick',
          xaxis: 'date',
            yaxis: 'val'

      }


      var candle_layout = {
        dragmode: 'zoom',
          margin: {
            r: 10,
            t: 25,
            b: 40,
            l: 60
          }};
          
      var layout = {
        grid: { rows: 2, columns: 1, pattern: 'independent' },
        barmode: 'overlay',
        dragmode: 'pan',
        yaxis: { domain: [0.6, 1], title: 'Y Axis 1' },
        yaxis2: { domain: [0, 0.4], title: 'Y Axis 2' },
        xaxis: {
          domain: [0, 1],
          matches: 'x2',
          title: 'Shared X Axis'
        },
        xaxis2: {
          domain: [0, 1],
          matches: 'x',
          anchor: 'y2'
        },
        height: 500,
        showlegend: true,
        title: 'Two vertically stacked plots with linked X-axis',
        updatemenus: [{
          buttons: [
            {
              method: 'restyle',
              args: ['visible', [true, false, true]],
              label: 'Price Plot'
            },
            {
              method: 'restyle',
              args: ['visible', [false, true, true]],
              label: 'Bar Chart'
            }
          ],
          direction: 'down',
          pad: { 'r': 10, 't': 10 },
          showactive: true,
          x: 0.1,
          xanchor: 'left',
          y: 1.1,
          yanchor: 'top'
        }]
      };

      var config = {
        scrollZoom: true
        // responsive: true 
      };

        
      const data = [price_plot, bar_chart, rsi_plot];
       Plotly.newPlot(chartEl, data, layout, config);
      Plotly.newPlot(chartCandle, [candlestick_plt],candle_layout)
    } catch (err) {
      console.error(err);
      error = 'Could not fetch data.';
    }
  };



  let query = "";
  let statusMessage = "Idle";
  let streamedContent = "";
  let savedPath = "";
  let errorMessage = "";
  let isRunning = false;

  let abortController: AbortController | null = null;

  async function startResearch() {
    const trimmed = query.trim();
    if (!trimmed || isRunning) return;

    abortController?.abort();
    abortController = new AbortController();

    isRunning = true;
    errorMessage = "";
    savedPath = "";
    streamedContent = "";
    statusMessage = "Connecting...";

    let endpoint = "http://localhost:8000/api/research/";
    // await axios.post('http://localhost:8000/api/research/', {
    //     ticker,
    //     start,
    //     end,
    //     rsi_period
    //   });

    try {
      const response = await fetch(endpoint, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ query: trimmed }),
        signal: abortController.signal,
      });

      if (!response.ok || !response.body) {
        throw new Error(`Request failed with status ${response.status}`);
      }

      const reader = response.body.getReader();
      const decoder = new TextDecoder();
      let buffer = "";

      while (true) {
        const { value, done } = await reader.read();
        if (done) break;

        buffer += decoder.decode(value, { stream: true });
        const frames = buffer.split("\n\n");
        buffer = frames.pop() ?? "";

        for (const frame of frames) {
          for (const line of frame.split("\n")) {
            if (!line.startsWith("data: ")) continue;
            const rawJson = line.slice(6).trim();
            if (!rawJson) continue;

            const payload = JSON.parse(rawJson);

            if (payload.type === "status") {
              statusMessage = payload.message ?? "";
            } else if (payload.type === "message") {
              // Replace or append depending on whether payload.content is a full snapshot or delta
              streamedContent = payload.content ?? streamedContent;
            } else if (payload.type === "done") {
              savedPath = payload.saved_to ?? "";
              if (payload.report) {
                streamedContent = payload.report;
              }
              statusMessage = savedPath ? `Done — saved to ${savedPath}` : "Done";
            } else if (payload.type === "error") {
              errorMessage = payload.message ?? "Unknown streaming error";
              statusMessage = "Error";
            }
          }
        }
      }
    } catch (err: unknown) {
      if (err instanceof DOMException && err.name === "AbortError") {
        statusMessage = "Cancelled";
      } else {
        errorMessage = err instanceof Error ? err.message : String(err);
        statusMessage = "Error";
      }
    } finally {
      isRunning = false;
      abortController = null;
    }
  }

  function cancelResearch() {
    abortController?.abort();
  }

  onDestroy(() => {
    abortController?.abort();
  });
</script>

<div class="research-panel">
  <form on:submit|preventDefault={startResearch} class="controls">
    <input
      type="text"
      bind:value={query}
      placeholder="e.g. NVDA"
      disabled={isRunning}
    />
    <button type="submit" disabled={isRunning || !query.trim()}>
      {isRunning ? "Running..." : "Run Research"}
    </button>
    {#if isRunning}
      <button type="button" on:click={cancelResearch}>Cancel</button>
    {/if}
  </form>

  <div class="status-box">
    <strong>Status:</strong> {statusMessage}
    {#if savedPath}
      <div class="saved-path">Saved report: <code>{savedPath}</code></div>
    {/if}
    {#if errorMessage}
      <div class="error-text">{errorMessage}</div>
    {/if}
  </div>

  <pre class="output-box">{streamedContent}</pre>
</div>

<style>
  .research-panel {
    max-width: 900px;
    margin: 2rem auto;
    font-family: system-ui, -apple-system, sans-serif;
  }

  .controls {
    display: flex;
    gap: 0.5rem;
    margin-bottom: 1rem;
  }

  input {
    flex: 1;
    padding: 0.5rem 0.75rem;
  }

  button {
    padding: 0.5rem 0.9rem;
    cursor: pointer;
  }

  .status-box {
    background: #f4f4f4;
    padding: 0.75rem;
    border-radius: 6px;
    margin-bottom: 1rem;
  }

  .saved-path {
    margin-top: 0.35rem;
    font-size: 0.9rem;
  }

  .error-text {
    margin-top: 0.35rem;
    color: #b91c1c;
    font-weight: 600;
  }

  .output-box {
    background: #111;
    color: #eee;
    padding: 1rem;
    border-radius: 6px;
    white-space: pre-wrap;
    min-height: 240px;
        max-height: 50vh;
    overflow-y: auto;
  }
</style>

<main>
  <h1>📈 Stock Plot</h1>
  <div>
    <input bind:value={ticker} placeholder="Ticker (e.g. AAPL)" />
    <input type="date" bind:value={start} />
    <input type="date" bind:value={end} />
    <button on:click={fetchPlot}>Fetch Plot</button>
  </div>

  {#if error}
    <p style="color:red">{error}</p>
  {/if}

  <div bind:this={chartEl} style="width: 100%; height: 500px;"></div>
  <div bind:this={chartCandle} style="width: 100%; height: 500px;"></div>

</main>
