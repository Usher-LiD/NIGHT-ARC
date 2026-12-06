#include "v13b_timing_guard.h"
#include <string.h>
static unsigned diff(int a,int b){return (unsigned)(a>=b?a-b:b-a);}
int v13b_timing_same(const v13b_timing *a,const v13b_timing *b){
    return a && b && a->h==b->h && a->v==b->v &&
           a->ht==b->ht && a->vt==b->vt &&
           a->interlace==b->interlace &&
           diff(a->rate100,b->rate100)<=V13B_RATE_JITTER_100;
}
void v13b_guard_init(v13b_guard *g,v13b_timing baseline){
    memset(g,0,sizeof(*g));g->baseline=baseline;
}
v13b_action v13b_guard_observe(v13b_guard *g,int valid,const v13b_timing *sample){
    if(!valid || !sample){
        g->invalid_count++;
        g->candidate_count=0;
        return g->invalid_count>=V13B_LOSS_CONFIRM_SAMPLES ? V13B_LOSS_CONFIRMED : V13B_HOLD;
    }
    g->invalid_count=0;
    if(v13b_timing_same(&g->baseline,sample)){
        g->candidate_count=0;
        return V13B_KEEP;
    }
    if(g->candidate_count==0 || !v13b_timing_same(&g->candidate,sample)){
        g->candidate=*sample;
        g->candidate_count=1;
        return V13B_HOLD;
    }
    g->candidate_count++;
    if(g->candidate_count<V13B_CHANGE_CONFIRM_SAMPLES)return V13B_HOLD;
    g->baseline=g->candidate;
    g->candidate_count=0;
    return V13B_SWITCH_CONFIRMED;
}
