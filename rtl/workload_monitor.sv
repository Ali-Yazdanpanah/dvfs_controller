//=============================================================================
// workload_monitor.sv - Workload / Bus Busyness Moving Average
// DVFS Controller for Xilinx FPGA SoC
//=============================================================================
// Monitors a workload signal (e.g. FIFO occupancy or busy count) and
// computes a moving average over N clock cycles. Output is workload level
// 0..100 (or 8-bit) for the DVFS decision engine.
//=============================================================================

module workload_monitor #(
  parameter int WINDOW_N   = 32,   // Moving average window (N cycles)
  parameter int WORKLOAD_W = 8,    // Input workload width (e.g. 0-255)
  parameter int LEVEL_W    = 8     // Output level width (0-100 or 0-255)
) (
  input  logic              clk,
  input  logic              rst,
  input  logic [WORKLOAD_W-1:0] workload,   // e.g. FIFO count or busy cycles
  output logic [LEVEL_W-1:0]   workload_level  // 0..100 (or scaled 0..255)
);

  localparam int SUM_W = WORKLOAD_W + $clog2(WINDOW_N);

  logic [SUM_W-1:0] sum;
  logic [WORKLOAD_W-1:0] window [WINDOW_N];
  logic [WORKLOAD_W-1:0] oldest;
  int i;

  // Shift register: new sample at 0, oldest drops out at WINDOW_N-1
  assign oldest = window[WINDOW_N-1];

  always_ff @(posedge clk) begin
    if (rst) begin
      for (i = 0; i < WINDOW_N; i++)
        window[i] <= '0;
      sum <= '0;
    end else begin
      for (i = WINDOW_N - 1; i > 0; i--)
        window[i] <= window[i-1];
      window[0] <= workload;
      sum <= sum - oldest + workload;
    end
  end

  // Average = sum / N; scale to 0..100 for DVFS thresholds
  logic [SUM_W-1:0] avg_raw;
  assign avg_raw = sum / WINDOW_N;

  // Scale to 0..100: assume workload input 0..255 -> level 0..100
  always_ff @(posedge clk) begin
    if (rst)
      workload_level <= '0;
    else
      workload_level <= (avg_raw * 100) >> WORKLOAD_W;  // 0..100
  end

endmodule
