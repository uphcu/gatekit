// Synthetic flat NS18 gate-level netlist featuring a 4-bit stepped carry counter
// driving an unlock trigger (`done`). Useful for testing cone, support, counter,
// force, and runtime mux instrumentation without external CAD files.
module sample_counter (
  input wire clk,
  input wire rst_n,
  output wire done
);
  wire q0, q1, q2, q3;
  wire d0, d1, d2, d3;
  wire c1, c2, c3;
  wire n_and01, n_and23, n_done;

  // Bit 0: toggles every cycle (D depends only on self -> support = 0)
  NS18_INV g_inv0 ( .A(q0), .Y(d0) );
  NS18_DFFR ff_cnt0 ( .D(d0), .CK(clk), .RN(rst_n), .Q(q0) );

  // Bit 1: toggles when q0 == 1 (D depends on q0 -> support = 1)
  NS18_XOR2 g_xor1 ( .A(q1), .B(q0), .Y(d1) );
  NS18_DFFR ff_cnt1 ( .D(d1), .CK(clk), .RN(rst_n), .Q(q1) );

  // Bit 2: carry c1 = q0 & q1 (D depends on q0, q1 -> support = 2)
  NS18_AND2 g_c1 ( .A(q0), .B(q1), .Y(c1) );
  NS18_XOR2 g_xor2 ( .A(q2), .B(c1), .Y(d2) );
  NS18_DFFR ff_cnt2 ( .D(d2), .CK(clk), .RN(rst_n), .Q(q2) );

  // Bit 3: carry c2 = c1 & q2 (D depends on q0, q1, q2 -> support = 3)
  NS18_AND2 g_c2 ( .A(c1), .B(q2), .Y(c2) );
  NS18_XOR2 g_xor3 ( .A(q3), .B(c2), .Y(d3) );
  NS18_DFFR ff_cnt3 ( .D(d3), .CK(clk), .RN(rst_n), .Q(q3) );

  // Trigger output: done = q0 & q1 & q2 & q3
  NS18_AND2 g_t01 ( .A(q0), .B(q1), .Y(n_and01) );
  NS18_AND2 g_t23 ( .A(q2), .B(q3), .Y(n_and23) );
  NS18_AND2 g_done ( .A(n_and01), .B(n_and23), .Y(n_done) );
  assign done = n_done;
endmodule
