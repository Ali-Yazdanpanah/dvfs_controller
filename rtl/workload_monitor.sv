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

  localparam int SUM_W  = WORKLOAD_W + $clog2(WINDOW_N);
  localparam int PTR_W  = $clog2(WINDOW_N);
  localparam int MAX_IN = (1 << WORKLOAD_W) - 1;   // full-scale input (e.g. 255)

  logic [SUM_W-1:0]      sum;
  logic [WORKLOAD_W-1:0] window [WINDOW_N];
  logic [PTR_W-1:0]      wr_ptr;                   // slot to overwrite == oldest sample
  logic [WORKLOAD_W-1:0] oldest;

  // Circular buffer: the slot at wr_ptr currently holds the oldest sample
  // (written WINDOW_N cycles ago). The running sum (sum - oldest + new) keeps
  // the moving average in O(1) without shifting every element each cycle.
  assign oldest = window[wr_ptr];

  always_ff @(posedge clk) begin
    if (rst) begin
      for (int i = 0; i < WINDOW_N; i++)
        window[i] <= '0;
      sum    <= '0;
      wr_ptr <= '0;
    end else begin
      sum            <= sum - oldest + workload;
      window[wr_ptr] <= workload;
      wr_ptr         <= (wr_ptr == WINDOW_N-1) ? '0 : wr_ptr + 1'b1;
    end
  end

  // Average = sum / N
  logic [SUM_W-1:0] avg_raw;
  assign avg_raw = sum / WINDOW_N;

  // Scale 0..MAX_IN -> 0..100. Divide by MAX_IN (255), not 2**WORKLOAD_W (256),
  // so the level reaches a true 100 at full-scale input instead of topping out
  // at 99. The divisor is a compile-time constant, so synthesis maps this to a
  // multiply-by-reciprocal rather than a runtime divider.
  always_ff @(posedge clk) begin
    if (rst)
      workload_level <= '0;
    else
      workload_level <= (avg_raw * 100) / MAX_IN;   // 0..100, hits 100 at full scale
  end

endmodule
