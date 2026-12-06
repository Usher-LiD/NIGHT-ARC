"""Specialize the bounded slot trial for a 360-frame resident reader."""
import sys
from pathlib import Path
from runpy import run_path

base = run_path(str(Path(__file__).with_name("prepare-burst.py")))
edit, drv, vf, hdr = (base[name] for name in ("edit", "drv", "vf", "hdr"))
edit(hdr, "unsigned int retained;", "unsigned int retained, outstanding;")
edit(hdr, "unsigned int turn, matches, seq;", "unsigned int turn, matches, seq, returned_seq;\n            u64 irq_ns;")
edit(vf, "p->nac_hold.retained < 3 &&", "p->nac_hold.retained < 360 && p->nac_hold.outstanding < 3 &&")
edit(vf, "p->nac_hold.retained++;", "p->nac_hold.retained++;\n                    p->nac_hold.outstanding++;")
edit(vf, 'nac_burst_hold epoch=%llu slot=%u seq=%u\\n', 'nac_burst_hold epoch=%llu slot=%u seq=%u irq_ns=%llu\\n')
edit(vf, 'p->nac_hold.epoch, vf->index, s->seq);', 'p->nac_hold.epoch, vf->index, s->seq, s->irq_ns);')
# Keep sampling until capture stops, including the last re-use of every frame.
edit(drv, 'devp->frame_cnt >= 6 && devp->frame_cnt < 130 &&', 'devp->frame_cnt >= 6 &&')
edit(drv, 's->returned = true;', '''s->returned = true;
                    s->returned_seq = s->seq;
                    p->nac_hold.outstanding--;''')
edit(drv, 'devp->stats.wr_done_irq_cnt : 0;\n            }', '''devp->stats.wr_done_irq_cnt : 0;
                if (s->seq) {
                    s->irq_ns = ktime_get_ns();
                    if (s->returned_seq && !s->returned && s->matches == 1) {
                        pr_info("nac_stream_rewrite epoch=%llu slot=%u old=%u new=%u base=%#x ns=%llu\\n",
                                pool->epoch, i, s->returned_seq, s->seq, base, s->irq_ns);
                        s->returned_seq = 0;
                    }
                }
            }''')
