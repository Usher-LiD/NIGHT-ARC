const curves={
  'Spline':['场景自适应（默认）','根据场景平均亮度调整曲线转折点。对比暗场时，可以先把它作为基准。'],
  'BT.2390':['高光平滑收拢','亮度较低的一段保持线性，再逐渐压缩高光。可以观察路灯周围的光晕过渡。'],
  'Möbius':['保留近黑比例','近黑区域保留线性关系，越过转折点后再压缩较亮部分。'],
  'BT.2446 A':['HDR 转 SDR 标准法','按 ITU 的方法 A 把 HDR 亮度映射到 SDR，可作为投影上的标准转换对照。'],
  'ST 2094-40':['贝塞尔曲线','由 libplacebo 生成 ST 2094-40 曲线。要使用片源提供的曲线，请选 HDR10+ 自带曲线。'],
  'ST 2094-10':['兼顾场景平均亮度','同时参考平均亮度、最高亮度和最低亮度。可对比同样有亮招牌的夜景与日景。'],
  'Reinhard':['渐进压缩亮部','越亮的部分压缩越多，亮部过渡柔和，中间亮度也会随之改变。'],
  'Hable':['电影感明暗过渡','兼顾暗部和高光层次，画面的整体亮度可能明显改变。'],
  'Gamma':['幂函数压缩','用幂函数压缩亮度，画面可能显得偏平。下方的 Gamma 修正是另一项独立调节。'],
  'Linear (PQ)':['按感知亮度缩放','在 PQ 刻度上等比例缩放整个范围，明暗层次保留，整体亮度可能变化明显。'],
  'Linear light':['按实际亮度缩放','所有亮度按同一比例缩放。高峰值 HDR 转 SDR 时，夜景可能明显变暗。'],
  'Clip':['超限直接截断','范围内的亮度保留，超过幕面亮度峰值的部分压成同一亮度。可用灯芯或云层查看哪些高光层次会丢失。']
};

const NacScopes=(()=>{
  'use strict';
  const PQ_M1=2610/16384, PQ_M2=(2523/4096)*128;
  const PQ_C1=3424/4096, PQ_C2=(2413/4096)*32, PQ_C3=(2392/4096)*32;
  const CIE_GAMUTS={
    bt2020:[[0.5568,0.5165],[0.0556,0.5868],[0.1593,0.1258]],
    dci_p3:[[0.4964,0.5203],[0.0991,0.5779],[0.1754,0.1579]],
    bt709:[[0.4507,0.5229],[0.1250,0.5625],[0.1754,0.1579]]
  };
  const D65=[0.1978,0.4683];

  function clamp01(x){return x<=0?0:(x>=1?1:x)}
  function nitsToPq(nits){
    const y=clamp01(Number(nits||0)/10000);
    if(y<=0)return 0;
    const ym=Math.pow(y,PQ_M1);
    return Math.pow((PQ_C1+PQ_C2*ym)/(1+PQ_C3*ym),PQ_M2);
  }
  function pqToNits(pq){
    const p=clamp01(Number(pq||0));
    if(p<=0)return 0;
    if(p>=1)return 10000;
    const e=Math.pow(p,1/PQ_M2);
    const num=Math.max(0,e-PQ_C1);
    const den=Math.max(1e-6,PQ_C2-PQ_C3*e);
    return 10000*Math.pow(num/den,1/PQ_M1);
  }

  function hlgToNits(u){
    const v=clamp01(Number(u||0));
    const e=v<=0.5?(v*v)/3:((Math.exp((v-0.55991073)/0.17883277)+0.28466892)/12);
    return Math.min(1000,Math.max(0,1000*e));
  }

  function buildRpuAnchors(rm,dstPeakNits,dstBlackNits,liveDstPeakNits){
    const x0Raw=clamp01((rm[2]||0)/4096);
    const x2=Math.min(1,Math.max(3e-4,(rm[4]||3079)/4096));
    const x1=Math.min(x2-1e-4,Math.max(2e-4,(rm[9]>0?rm[9]/4095:(rm[3]||1600)/4096)));
    const x0=Math.max(0,Math.min(0.9,x0Raw,x1-1e-4));
    const blackPq=nitsToPq(Math.max(0.0005,dstBlackNits||0.005));
    const topPq=nitsToPq(Math.max(20,dstPeakNits||100));
    const liveTopPq=nitsToPq(Math.max(20,liveDstPeakNits||100));
    const liveY1=rm[10]>0?(rm[10]/4095):Math.min(x1,liveTopPq*0.82);
    const liveComp=Math.max(0,x1-liveY1);
    let midComp=0;
    if(x2>topPq+1e-5){
      const ratio=(x2>liveTopPq+1e-3)?((x2-topPq)/(x2-liveTopPq)):clamp01((x2-topPq)/Math.max(0.08,x2-x1));
      midComp=Math.min(Math.max(0,x1-blackPq-0.01),liveComp>1e-4?(liveComp*ratio):((x2-topPq)*0.32));
    }
    const y1=Math.min(topPq,Math.max(blackPq,x1-midComp));
    const y2=Math.min(y1+(x2-x1),topPq);
    const y0=Math.max(y1-(x1-x0),blackPq);
    const r0=Math.max(0,(y1-y0)/Math.max(1e-5,x1-x0));
    const r2=Math.max(0,(y2-y1)/Math.max(1e-5,x2-x1));
    return {x:[x0,x1,x2],y:[y0,y1,y2],s:[r0*r0,Math.max(0,1-(x1-y1)),r2*r2],blackPq,topPq};
  }

  function sampleRpuHermitePq(x,anc){
    const X=anc.x, Y=anc.y, S=anc.s;
    let y;
    if(x<=X[0]){
      y=Y[0]+S[0]*(x-X[0]);
    }else if(x>=X[2]){
      y=Y[2]+S[2]*(x-X[2]);
    }else{
      const g=x>X[1]?1:0;
      const xa=X[g], xb=X[g+1], ya=Y[g], yb=Y[g+1], ma=S[g], mb=S[g+1];
      const h=xb-xa, t=h>1e-9?((x-xa)/h):0;
      const t2=t*t, t3=t2*t;
      y=ya*(2*t3-3*t2+1)+h*(t-2*t2+t3)*ma+yb*(3*t2-2*t3)+h*(t3-t2)*mb;
    }
    return clamp01(y);
  }

  function applyRpuTrimPq(yPq,rm,anc,applyTrims){
    let y=yPq;
    if(applyTrims && rm[5]){
      const slope=(rm[6]||10000)/10000, offs=(rm[7]||0)/10000, power=(rm[8]||10000)/10000;
      if(Math.abs(slope-1)>1e-4 || Math.abs(offs)>1e-4 || Math.abs(power-1)>1e-4){
        const isCm4=rm[1]>=40;
        const lo=isCm4?anc.blackPq:0;
        const range=isCm4?Math.max(1e-6,anc.topPq-lo):1;
        const tx=((y-lo)/range)*slope+offs;
        const tp=tx>0?Math.pow(Math.min(tx,1),power):0;
        y=lo+range*tp;
      }
    }
    return Math.min(anc.topPq,Math.max(anc.blackPq,y));
  }

  function evalPlaceboCurvePq(x,curveKey,srcPeakNits,srcAvgNits,dstPeakNits,dstBlackNits){
    const sMaxN=Math.max(dstPeakNits,srcPeakNits||1000,100.1);
    const sAvgN=Math.max(1,Math.min(sMaxN*0.8,srcAvgNits||120));
    const sMinPq=nitsToPq(0.005);
    const sMaxPq=nitsToPq(sMaxN);
    const dMinPq=nitsToPq(Math.max(0.0005,dstBlackNits||0.005));
    const dMaxPq=nitsToPq(Math.max(20,dstPeakNits||100));
    if(x<=sMinPq)return dMinPq;
    if(sMaxPq<=dMaxPq+1e-4)return Math.min(dMaxPq,Math.max(dMinPq,x));
    if(curveKey==='clip')return Math.min(dMaxPq,Math.max(dMinPq,x));
    if(curveKey==='linear'){
      const t=clamp01((x-sMinPq)/Math.max(1e-5,sMaxPq-sMinPq));
      return dMinPq+t*(dMaxPq-dMinPq);
    }
    if(curveKey==='linearlight'){
      const inN=pqToNits(x);
      const outN=Math.min(dstPeakNits,inN*(dstPeakNits/sMaxN));
      return Math.max(dMinPq,nitsToPq(outN));
    }
    if(curveKey==='gamma'){
      const t=clamp01((x-sMinPq)/Math.max(1e-5,sMaxPq-sMinPq));
      return dMinPq+Math.pow(t,1.18)*(dMaxPq-dMinPq);
    }
    if(curveKey==='reinhard'){
      const inL=pqToNits(x)/sMaxN, dRatio=dstPeakNits/sMaxN;
      const c=(1+dRatio)/(Math.max(1e-4,dRatio));
      const m=inL*(1+inL/(c*c))/(1+inL);
      return Math.min(dMaxPq,Math.max(dMinPq,nitsToPq(m*dstPeakNits/Math.max(1e-4,dRatio/(1+dRatio)))));
    }
    if(curveKey==='hable'){
      const f=v=>{const A=0.15,B=0.50,C=0.10,D=0.20,E=0.02,F=0.30;return ((v*(A*v+C*B)+D*E)/(v*(A*v+B)+D*F))-E/F};
      const inN=pqToNits(x)*4/sMaxN;
      const yn=clamp01(f(inN)/Math.max(1e-5,f(4)));
      return dMinPq+yn*(dMaxPq-dMinPq);
    }
    if(curveKey==='bt2446a'){
      const pHdr=1+32*Math.pow(sMaxN/10000,1/2.4);
      const pSdr=1+32*Math.pow(dstPeakNits/10000,1/2.4);
      const yp=Math.pow(pqToNits(x)/sMaxN,1/2.4);
      const y1=Math.log(1+(pHdr-1)*yp)/Math.log(pHdr);
      let yc=y1<=0.7399?1.0770*y1:(y1<0.9909?(-1.1510*y1*y1+2.7811*y1-0.6302):(0.5000*y1+0.5000));
      const ySdr=Math.pow((Math.pow(pSdr,yc)-1)/Math.max(1e-5,pSdr-1),2.4);
      return Math.min(dMaxPq,Math.max(dMinPq,nitsToPq(dstBlackNits+ySdr*(dstPeakNits-dstBlackNits))));
    }
    const avgPq=nitsToPq(sAvgN);
    const kneeFrac=curveKey==='mobius'?0.72:(curveKey==='st2094-40'?0.64:(curveKey==='st2094-10'?clamp01(0.48+0.25*(avgPq/Math.max(0.2,dMaxPq))):(curveKey==='bt2390'?0.76:clamp01(0.58+0.22*(avgPq/Math.max(0.2,dMaxPq))))));
    const ks=dMinPq+kneeFrac*(dMaxPq-dMinPq);
    if(x<=ks)return x;
    if(x>=sMaxPq)return dMaxPq;
    const t=clamp01((x-ks)/Math.max(1e-5,sMaxPq-ks));
    if(curveKey==='mobius'){
      const j=ks, a=-j*j*(sMaxPq-2*j+dMaxPq)/Math.max(1e-5,(sMaxPq-j)*(dMaxPq-j));
      const b=(j*j-2*j*dMaxPq+dMaxPq*sMaxPq)/Math.max(1e-5,dMaxPq-j);
      return Math.min(dMaxPq,Math.max(ks,(b*b+2*b*j+j*j)/Math.max(1e-5,b-a)*(x+a)/Math.max(1e-5,x+b)));
    }
    const t2=t*t, t3=t2*t;
    const h00=2*t3-3*t2+1, h10=t3-2*t2+t, h01=-2*t3+3*t2;
    const m0=Math.min((dMaxPq-ks)*1.85,sMaxPq-ks);
    return Math.min(dMaxPq,ks+h00*0+h10*m0+h01*(dMaxPq-ks));
  }

  function pqToDisplayCode(yPq,dstPeakNits,dstBlackNits,gammaVal,hdr10Peak){
    if(hdr10Peak)return clamp01(yPq);
    const bPq=nitsToPq(Math.max(0.0001,dstBlackNits||0.005));
    const pPq=nitsToPq(Math.max(20,dstPeakNits||100));
    const span=Math.max(1e-6,pPq-bPq);
    let u=clamp01((yPq-bPq)/span);
    let gm=Number(gammaVal||1);
    if(gm>1.6 && gm<=3.2)gm/=2.2;
    if(!(gm>=0.8 && gm<=1.2))gm=1.0;
    return (gm!==1.0 && u>0)?clamp01(Math.pow(u,1/gm)):u;
  }

  function evalPreviewCurve65(snap,ui){
    const cv=snap?.curve||{};
    const act=Array.isArray(cv.pts_active_65)&&cv.pts_active_65.length===65?cv.pts_active_65:null;
    if(!ui||snap?.engine==='passthrough'){
      return act||Array.from({length:65},(_,k)=>k/64);
    }
    const domain=snap?.domain||'pq';
    const dstPeak=Number(ui.peak)||Number(cv.target_peak_nits)||100;
    const dstBlack=ui.black!==''&&ui.black!=null?Number(ui.black):Number(cv.target_black_nits??0.005);
    const gamma=Number(ui.gamma)||Number(cv.gamma)||1;
    const hdr10Peak=Boolean(ui.hdr10Peak);
    const curveKey=(ui.curve==='source'?'st2094-40':ui.curve)||cv.curve_name||'spline';
    const rpuMode=ui.rpuMode||cv.mode||'dv_ref';
    const trimsOn=ui.trimsOn!==undefined?Boolean(ui.trimsOn):Boolean(cv.trims_enabled);
    const matchesLive=(
      act &&
      Math.abs(dstPeak-Number(cv.target_peak_nits||100))<0.5 &&
      Math.abs(dstBlack-Number(cv.target_black_nits??0.005))<0.0005 &&
      Math.abs(gamma-Number(cv.gamma||1))<0.01 &&
      hdr10Peak===(snap?.output_range==='hdr10_peak') &&
      (ui.isTvled?(rpuMode===cv.mode && trimsOn===Boolean(cv.trims_enabled) && (rpuMode==='dv_ref'||curveKey===cv.curve_name)):(curveKey===cv.curve_name))
    );
    if(matchesLive)return act;

    const rm=Array.isArray(cv.rpu_math)&&cv.rpu_math.length>=12?cv.rpu_math:null;
    const hasRpu=Boolean(domain==='pq' && ui.isTvled && !snap?.dvfix_active && rm && rm[0]===1 && rm[4]>rm[2]);
    const anc=hasRpu?buildRpuAnchors(rm,dstPeak,dstBlack,Number(cv.target_peak_nits)||100):null;
    const srcPeak=Number(cv.l1_max_nits)||(domain==='hlg'?1000:1000);
    const srcAvg=Number(cv.l1_avg_nits)||120;
    const pts=new Array(65);
    let prev=0;
    for(let k=0;k<65;k++){
      const uAxis=k/64;
      const x=domain==='hlg'?nitsToPq(hlgToNits(uAxis)):uAxis;
      let yPq;
      if(hasRpu && rpuMode==='dv_ref'){
        yPq=applyRpuTrimPq(sampleRpuHermitePq(x,anc),rm,anc,trimsOn);
      }else if(hasRpu && rpuMode==='hybrid'){
        const yDv=sampleRpuHermitePq(x,anc);
        const xA=anc.x[1], xB=xA+0.55*Math.max(1e-3,anc.x[2]-xA);
        let yUntrimmed;
        if(x<=xA){
          yUntrimmed=yDv;
        }else{
          let yUsr=evalPlaceboCurvePq(x,curveKey,srcPeak,srcAvg,dstPeak,dstBlack);
          const yDvAtA=sampleRpuHermitePq(xA,anc);
          const yUsrAtA=evalPlaceboCurvePq(xA,curveKey,srcPeak,srcAvg,dstPeak,dstBlack);
          if(anc.topPq>yUsrAtA+1e-5){
            yUsr=yDvAtA+(yUsr-yUsrAtA)*Math.max(0,(anc.topPq-yDvAtA)/(anc.topPq-yUsrAtA));
          }else{
            yUsr=Math.max(yUsr,yDvAtA);
          }
          if(x>=xB){
            yUntrimmed=Math.max(yUsr,yDvAtA);
          }else{
            const t=(x-xA)/(xB-xA), w=t*t*(3-2*t);
            yUntrimmed=yDv*(1-w)+yUsr*w;
          }
        }
        yPq=applyRpuTrimPq(yUntrimmed,rm,anc,trimsOn);
      }else if(hasRpu && rpuMode==='custom'){
        yPq=applyRpuTrimPq(evalPlaceboCurvePq(x,curveKey,srcPeak,srcAvg,dstPeak,dstBlack),rm,anc,trimsOn);
      }else{
        yPq=evalPlaceboCurvePq(x,curveKey,srcPeak,srcAvg,dstPeak,dstBlack);
      }
      const code=Math.max(prev,pqToDisplayCode(yPq,dstPeak,dstBlack,gamma,hdr10Peak));
      prev=code;
      pts[k]=code;
    }
    return pts;
  }

  function prepCanvas(canvas){
    if(!canvas)return null;
    const dpr=Math.min(2.5,window.devicePixelRatio||1);
    const rect=canvas.getBoundingClientRect();
    const cssW=Math.max(120,Math.round(rect.width||canvas.width||320));
    const cssH=Math.max(120,Math.round(rect.height||canvas.height||200));
    const pw=Math.round(cssW*dpr), ph=Math.round(cssH*dpr);
    if(canvas.width!==pw||canvas.height!==ph){canvas.width=pw;canvas.height=ph}
    const ctx=canvas.getContext('2d');
    ctx.setTransform(dpr,0,0,dpr,0,0);
    ctx.clearRect(0,0,cssW,cssH);
    return {ctx,w:cssW,h:cssH};
  }

  function drawGrid(ctx,x0,y0,w,h,cols=4,rows=4){
    ctx.save();
    ctx.strokeStyle='rgba(125,165,188,0.16)';
    ctx.lineWidth=1;
    for(let i=1;i<cols;i++){
      const x=Math.round(x0+(w*i)/cols)+0.5;
      ctx.beginPath();ctx.moveTo(x,y0);ctx.lineTo(x,y0+h);ctx.stroke();
    }
    for(let j=1;j<rows;j++){
      const y=Math.round(y0+(h*j)/rows)+0.5;
      ctx.beginPath();ctx.moveTo(x0,y);ctx.lineTo(x0+w,y);ctx.stroke();
    }
    ctx.strokeStyle='rgba(125,165,188,0.28)';
    ctx.strokeRect(x0+0.5,y0+0.5,w-1,h-1);
    ctx.restore();
  }

  function drawHistAndCurves(canvas,snap,opts={}){
    const surface=prepCanvas(canvas);
    if(!surface)return;
    const {ctx,w,h}=surface;
    const padL=36, padR=14, padT=14, padB=24;
    const pw=Math.max(40,w-padL-padR), ph=Math.max(40,h-padT-padB);
    drawGrid(ctx,padL,padT,pw,ph,5,4);

    const hist=opts.histOverride||snap?.hist_128||[];
    const domain=snap?.domain||'pq';
    const cv=snap?.curve||{};
    const dstPeak=Number(opts.targetPeakNits||cv.target_peak_nits||100);

    if(domain==='pq' && dstPeak>15 && dstPeak<9999){
      const cx=padL+nitsToPq(dstPeak)*pw;
      if(opts.showHardClipZone){
        const grd=ctx.createLinearGradient(cx,0,padL+pw,0);
        grd.addColorStop(0,'rgba(245,158,66,0.05)');
        grd.addColorStop(1,'rgba(245,102,66,0.19)');
        ctx.fillStyle=grd;
        ctx.fillRect(cx,padT,Math.max(0,padL+pw-cx),ph);
      }
      ctx.save();
      ctx.strokeStyle='rgba(245,176,78,0.82)';
      ctx.setLineDash([4,3]);
      ctx.lineWidth=1.3;
      ctx.beginPath();ctx.moveTo(cx,padT);ctx.lineTo(cx,padT+ph);ctx.stroke();
      ctx.restore();
    }

    if(hist.length>=16){
      const grad=ctx.createLinearGradient(0,padT,0,padT+ph);
      grad.addColorStop(0,'rgba(116,212,255,0.46)');
      grad.addColorStop(1,'rgba(56,142,196,0.07)');
      ctx.beginPath();
      ctx.moveTo(padL,padT+ph);
      for(let i=0;i<hist.length;i++){
        const hv=Math.pow(clamp01(hist[i]),0.56);
        const x=padL+(i/(hist.length-1))*pw;
        const y=padT+ph-hv*(ph-4);
        ctx.lineTo(x,y);
      }
      ctx.lineTo(padL+pw,padT+ph);
      ctx.closePath();
      ctx.fillStyle=grad;
      ctx.fill();

      ctx.beginPath();
      for(let i=0;i<hist.length;i++){
        const hv=Math.pow(clamp01(hist[i]),0.56);
        const x=padL+(i/(hist.length-1))*pw;
        const y=padT+ph-hv*(ph-4);
        if(i===0)ctx.moveTo(x,y);else ctx.lineTo(x,y);
      }
      ctx.strokeStyle='rgba(126,212,255,0.75)';
      ctx.lineWidth=1.2;
      ctx.stroke();
    }

    const ref65=cv.pts_ref_65||[];
    const act65=opts.previewPts||cv.pts_active_65||[];
    const live65=cv.pts_active_65||[];
    const drawCurve=(pts,stroke,width,dashed=false)=>{
      if(!Array.isArray(pts)||pts.length<2)return;
      ctx.save();
      if(dashed)ctx.setLineDash([5,4]);
      ctx.strokeStyle=stroke;
      ctx.lineWidth=width;
      ctx.beginPath();
      for(let k=0;k<pts.length;k++){
        const x=padL+(k/(pts.length-1))*pw;
        const y=padT+ph-clamp01(pts[k])*(ph-2);
        if(k===0)ctx.moveTo(x,y);else ctx.lineTo(x,y);
      }
      ctx.stroke();
      ctx.restore();
    };

    if(ref65.length===65)drawCurve(ref65,'rgba(172,188,196,0.58)',1.4,true);
    if(opts.previewPts && live65.length===65 && opts.previewPts!==live65){
      drawCurve(live65,'rgba(164,216,238,0.45)',1.5,false);
    }
    drawCurve(act65,'#d7ee9d',2.2,false);

    ctx.fillStyle='#9eb2ba';
    ctx.font='11px "Segoe UI",sans-serif';
    ctx.textAlign='right';
    for(const [lbl,yv] of [['100%',0],['50%',0.5],['0%',1]]){
      ctx.fillText(lbl,padL-5,padT+yv*ph+4);
    }
    ctx.textAlign='center';
    if(domain==='pq'){
      for(const [lbl,nit] of [['0.1',0.1],['1',1],['10',10],['100',100],['1k',1000],['4k',4000],['10k',10000]]){
        const x=padL+nitsToPq(nit)*pw;
        if(x>=padL+8 && x<=padL+pw-6)ctx.fillText(lbl,x,padT+ph+15);
      }
    }else{
      for(const [lbl,f] of [['0%',0],['25%',0.25],['50%',0.5],['75%',0.75],['100%',1]]){
        ctx.fillText(lbl,padL+f*pw,padT+ph+15);
      }
    }
  }

  function drawParadeOrTimeline(canvas,snap,trFn){
    const surface=prepCanvas(canvas);
    if(!surface)return;
    const {ctx,w,h}=surface;
    const padL=32, padR=12, padT=14, padB=22;
    const pw=Math.max(40,w-padL-padR), ph=Math.max(40,h-padT-padB);
    const par=snap?.parade_64;
    if(par?.avail && Array.isArray(par.r) && par.r.length>=8){
      const gap=8, colW=(pw-gap*2)/3;
      const chans=[
        ['R',par.r,'rgba(244,98,106,0.92)','rgba(244,98,106,0.24)'],
        ['G',par.g,'rgba(98,224,148,0.92)','rgba(98,224,148,0.24)'],
        ['B',par.b,'rgba(98,172,250,0.92)','rgba(98,172,250,0.24)']
      ];
      chans.forEach(([lbl,cols,stroke,fill],ci)=>{
        const x0=padL+ci*(colW+gap);
        drawGrid(ctx,x0,padT,colW,ph,2,4);
        ctx.beginPath();
        for(let i=0;i<cols.length;i++){
          const x=x0+(i/(cols.length-1))*colW;
          const y95=padT+ph-clamp01(cols[i][2]/1000)*(ph-2);
          if(i===0)ctx.moveTo(x,y95);else ctx.lineTo(x,y95);
        }
        for(let i=cols.length-1;i>=0;i--){
          const x=x0+(i/(cols.length-1))*colW;
          const y10=padT+ph-clamp01(cols[i][0]/1000)*(ph-2);
          ctx.lineTo(x,y10);
        }
        ctx.closePath();ctx.fillStyle=fill;ctx.fill();

        ctx.beginPath();
        for(let i=0;i<cols.length;i++){
          const x=x0+(i/(cols.length-1))*colW;
          const y50=padT+ph-clamp01(cols[i][1]/1000)*(ph-2);
          if(i===0)ctx.moveTo(x,y50);else ctx.lineTo(x,y50);
        }
        ctx.strokeStyle=stroke;ctx.lineWidth=1.5;ctx.stroke();
        ctx.fillStyle=stroke;ctx.font='600 11px "Segoe UI",sans-serif';ctx.textAlign='center';
        ctx.fillText(lbl,x0+colW/2,padT+ph+15);
      });
      ctx.fillStyle='#9eb2ba';ctx.font='11px "Segoe UI",sans-serif';ctx.textAlign='right';
      for(const [lbl,nit] of [['10k',10000],['100',100],['0.1',0.1]]){
        ctx.fillText(lbl,padL-4,padT+(1-nitsToPq(nit))*ph+4);
      }
      return;
    }

    drawGrid(ctx,padL,padT,pw,ph,4,4);
    const ring=snap?.luma_timeline_ring||[];
    if(ring.length>=2){
      const drawSeries=(idx,stroke,width,dashed=false)=>{
        ctx.save();
        if(dashed)ctx.setLineDash([4,3]);
        ctx.strokeStyle=stroke;ctx.lineWidth=width;
        ctx.beginPath();
        ring.forEach((pt,i)=>{
          const x=padL+(i/(ring.length-1))*pw;
          const y=padT+ph-nitsToPq(pt[idx]||0)*(ph-2);
          if(i===0)ctx.moveTo(x,y);else ctx.lineTo(x,y);
        });
        ctx.stroke();
        ctx.restore();
      };
      drawSeries(1,'rgba(164,216,238,0.65)',1.4,true);
      drawSeries(0,'#d7ee9d',2.0,false);
    }
    ctx.fillStyle='#9eb2ba';ctx.font='11px "Segoe UI",sans-serif';ctx.textAlign='right';
    for(const [lbl,nit] of [['10k',10000],['1k',1000],['100',100],['1',1]]){
      ctx.fillText(lbl,padL-4,padT+(1-nitsToPq(nit))*ph+4);
    }
    ctx.textAlign='center';
    ctx.fillText(trFn(snap?.hdcp_protected?'HDCP 硬件加密保护 · 15s 峰值/平均亮度轨迹':'15s 场景峰值与平均亮度轨迹 (-15s → Now)'),padL+pw/2,padT+ph+15);
  }

  function drawCieVector(canvas,snap){
    const surface=prepCanvas(canvas);
    if(!surface)return;
    const {ctx,w,h}=surface;
    const pad=16, side=Math.max(40,Math.min(w-pad*2,h-32));
    const x0=Math.round((w-side)/2), y0=12;
    drawGrid(ctx,x0,y0,side,side,3,3);
    const uv=(u,v)=>[x0+clamp01(u/0.62)*side, y0+side-clamp01(v/0.62)*side];
    const poly=(pts,stroke,width,dash=false)=>{
      ctx.save();
      if(dash)ctx.setLineDash([3,3]);
      ctx.strokeStyle=stroke;ctx.lineWidth=width;
      ctx.beginPath();
      pts.forEach((p,i)=>{const [px,py]=uv(p[0],p[1]);if(i===0)ctx.moveTo(px,py);else ctx.lineTo(px,py)});
      ctx.closePath();ctx.stroke();ctx.restore();
    };
    poly(CIE_GAMUTS.bt2020,'rgba(128,176,208,0.55)',1.2);
    poly(CIE_GAMUTS.dci_p3,'rgba(182,214,132,0.50)',1.1,true);
    poly(CIE_GAMUTS.bt709,'rgba(176,204,224,0.68)',1.1);
    const [wx,wy]=uv(D65[0],D65[1]);
    ctx.strokeStyle='rgba(225,238,246,0.75)';ctx.lineWidth=1;
    ctx.beginPath();ctx.moveTo(wx-4,wy);ctx.lineTo(wx+4,wy);ctx.moveTo(wx,wy-4);ctx.lineTo(wx,wy+4);ctx.stroke();

    const cie=snap?.cie_uv||{};
    if(Array.isArray(cie.lut_polygon_uv)&&cie.lut_polygon_uv.length>=3){
      poly(cie.lut_polygon_uv,'#69efb0',1.9);
    }
    const pts=cie.samples||[];
    for(let i=0;i<pts.length;i++){
      const p=pts[i];
      const [sx,sy]=uv(p[0],p[1]);
      ctx.fillStyle=`rgba(${p[2]},${p[3]},${p[4]},0.86)`;
      ctx.fillRect(sx-1.3,sy-1.3,2.6,2.6);
    }
    const cont=String(cie.container||'bt2020').toUpperCase().replace('BT','BT.');
    const lutTag=cie.lut_active?` · LUT ${String(cie.lut_slot||'').toUpperCase()}`:'';
    ctx.fillStyle='#9eb2ba';ctx.font='11px "Segoe UI",sans-serif';ctx.textAlign='center';
    ctx.fillText(`${cont}${lutTag}`,w/2,y0+side+15);
  }

  function drawTimingWave(canvas,snap,trFn){
    const surface=prepCanvas(canvas);
    if(!surface)return;
    const {ctx,w,h}=surface;
    const padL=28, padR=10, padT=12, padB=24;
    const pw=Math.max(40,w-padL-padR), ph=Math.max(40,h-padT-padB);
    drawGrid(ctx,padL,padT,pw,ph,3,4);
    if(snap?.engine==='gpu'){
      const bgt=Math.max(8,Number(snap.budget_ms||40.2));
      const maxMs=Math.max(25,bgt*1.18);
      const yBgt=padT+ph-(bgt/maxMs)*ph;
      ctx.save();
      ctx.strokeStyle='rgba(245,162,78,0.85)';ctx.setLineDash([4,3]);ctx.lineWidth=1.2;
      ctx.beginPath();ctx.moveTo(padL,yBgt);ctx.lineTo(padL+pw,yBgt);ctx.stroke();
      ctx.restore();
      const gr=snap.gpu_ms_ring||[];
      if(gr.length){
        ctx.beginPath();
        gr.forEach((ms,i)=>{
          const x=padL+(i/Math.max(1,gr.length-1))*pw;
          const y=padT+ph-clamp01(ms/maxMs)*(ph-2);
          if(i===0)ctx.moveTo(x,y);else ctx.lineTo(x,y);
        });
        if(gr.length===1)ctx.lineTo(padL+pw,padT+ph-clamp01(gr[0]/maxMs)*(ph-2));
        const last=gr[gr.length-1];
        ctx.strokeStyle=last>bgt?'#ff9868':'#d7ee9d';
        ctx.lineWidth=1.8;ctx.stroke();
        ctx.fillStyle='#9eb2ba';ctx.font='11px "Segoe UI",sans-serif';ctx.textAlign='center';
        ctx.fillText(`GPU ${last.toFixed(1)} / ${bgt.toFixed(1)} ms`,padL+pw/2,padT+ph+15);
      }else{
        ctx.fillStyle='#9eb2ba';ctx.font='11px "Segoe UI",sans-serif';ctx.textAlign='center';
        ctx.fillText(`Budget ${bgt.toFixed(1)} ms`,padL+pw/2,padT+ph+15);
      }
      ctx.fillStyle='#9eb2ba';ctx.font='10px "Segoe UI",sans-serif';ctx.textAlign='right';
      ctx.fillText(`${Math.round(maxMs)}`,padL-4,padT+8);
      ctx.fillText('0',padL-4,padT+ph+3);
      return;
    }

    const midY=padT+ph/2;
    ctx.strokeStyle='rgba(164,216,238,0.4)';ctx.beginPath();ctx.moveTo(padL,midY);ctx.lineTo(padL+pw,midY);ctx.stroke();
    const gl=snap?.genlock_lines_ring||[];
    if(gl.length){
      ctx.beginPath();
      gl.forEach((ln,i)=>{
        const x=padL+(i/Math.max(1,gl.length-1))*pw;
        const y=midY-Math.max(-1,Math.min(1,ln/8))*(ph/2-3);
        if(i===0)ctx.moveTo(x,y);else ctx.lineTo(x,y);
      });
      if(gl.length===1)ctx.lineTo(padL+pw,midY-Math.max(-1,Math.min(1,gl[0]/8))*(ph/2-3));
      ctx.strokeStyle='#a4d8ee';ctx.lineWidth=1.8;ctx.stroke();
      const last=gl[gl.length-1], ppm=Number(snap?.genlock_ppm||0);
      ctx.fillStyle='#9eb2ba';ctx.font='11px "Segoe UI",sans-serif';ctx.textAlign='center';
      ctx.fillText(`${last>=0?'+':''}${last} ln · ${ppm>=0?'+':''}${ppm} ppm`,padL+pw/2,padT+ph+15);
    }else{
      ctx.fillStyle='#9eb2ba';ctx.font='11px "Segoe UI",sans-serif';ctx.textAlign='center';
      ctx.fillText(trFn('直通零帧缓冲延迟'),padL+pw/2,padT+ph+15);
    }
    ctx.fillStyle='#9eb2ba';ctx.font='10px "Segoe UI",sans-serif';ctx.textAlign='right';
    ctx.fillText('+8',padL-4,padT+8);ctx.fillText('0',padL-4,midY+3);ctx.fillText('-8',padL-4,padT+ph+3);
  }

  return {evalPreviewCurve65,drawHistAndCurves,drawParadeOrTimeline,drawCieVector,drawTimingWave};
})();
