#include "v13d1_phy_policy.h"
#include <string.h>
void v13d1_phy_reset(struct v13d1_phy_policy *p){ memset(p,0,sizeof(*p)); }
int v13d1_phy_step(struct v13d1_phy_policy *p,int hw_live_open,
                    int physical_stable,uint64_t now_ms){
    if(!hw_live_open || physical_stable ||
       (p->streak && (now_ms<=p->last_ms ||
        now_ms-p->last_ms>V13D1_PHY_MAX_GAP_MS))){
        v13d1_phy_reset(p);
        if(!hw_live_open || physical_stable)return 0;
    }
    if(!p->streak)p->first_ms=now_ms;
    p->last_ms=now_ms;
    if(p->streak<100000)p->streak++;
    return p->streak>=V13D1_PHY_TICKS &&
           now_ms-p->first_ms>=V13D1_PHY_MIN_MS;
}
