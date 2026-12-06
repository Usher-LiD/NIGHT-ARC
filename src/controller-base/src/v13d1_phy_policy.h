#ifndef V13D1_PHY_POLICY_H
#define V13D1_PHY_POLICY_H
#include <stdint.h>
/* Hardware independent micro-policy: one frame of metadata or a short
 * physical unlock is NOT enough to request display protection. */
#define V13D1_PHY_TICKS 6U
#define V13D1_PHY_MIN_MS 120U
#define V13D1_PHY_MAX_GAP_MS 70U
struct v13d1_phy_policy {
    unsigned streak;
    uint64_t first_ms;
    uint64_t last_ms;
};
void v13d1_phy_reset(struct v13d1_phy_policy *p);
int v13d1_phy_step(struct v13d1_phy_policy *p, int hw_live_open,
                    int physical_stable, uint64_t now_ms);
#endif
