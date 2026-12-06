"""Enable the T7 GP0 900 MHz choice in the isolated ARM64 trial kernel."""
from pathlib import Path
import argparse

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--with-950", action="store_true")
options = parser.parse_args()

path = Path("common_drivers/drivers/clk/meson/t7.c")
source = path.read_text()
prefix = "#else\nstatic const struct pll_params_table t7_gp0_pll_table[] = {\n"
mux = "static u32 mux_table_mali[] = { 0, 3, 4, 5, 6};"
parents = "static const struct clk_parent_data t7_mali_0_1_parent_data[] = {"
for anchor in (prefix, mux, parents):
    if source.count(anchor) != 1:
        raise ValueError(f"Unexpected T7 driver at {anchor}")
# 24 MHz * 150 / 1 = 3600 MHz DCO. GP0's separate OD divides by four.
entries = "\tPLL_PARAMS(150, 1), /* NAC trial: 3600 MHz / 4 */\n"
if options.with_950:
    # M=158 + 1/3 using the T7 fractional PLL gives 3800 MHz DCO / 4.
    entries += "\tPLL_PARAMS(158, 1), /* NAC trial: base for fractional 950 MHz */\n"
source = source.replace(prefix, prefix + entries)
# The Cube's GPU node lists GP0 with clk_reg 0x200, selector 1 at bit 9.
# Append this parent so the existing frequency choices retain their indices.
source = source.replace(mux, "static u32 mux_table_mali[] = { 0, 3, 4, 5, 6, 1 };")
start = source.index(parents)
end = source.index("\n};", start)
source = source[:end] + "\n\t{ .hw = &t7_gp0_pll.hw }," + source[end:]
path.write_text(source)
