#!/usr/bin/env python3
"""Cycle-accurate reference model of the DVFS controller RTL.
Mirrors dvfs_top.sv + workload_monitor.sv + i2c_master_pmbus.sv (nonblocking semantics).
VARIANT 'orig' = committed RTL; 'fixed' = proposed fixes."""
import sys
S_STABLE,S_VOLTAGE_UP,S_WAIT_I2C_UP,S_CLOCK_UP,S_CLOCK_DOWN,S_VOLTAGE_DOWN,S_WAIT_I2C_DOWN=range(7)
PNAME={0:"PowerSave",1:"Balanced",2:"Performance"}
WINDOW_N=32;COOLDOWN=256;THRESH_HIGH=80;THRESH_LOW=30
VNOM=0x80;VMID=0x60;VMIN=0x40;DPERF=1;DBAL=2;DSAVE=4;TRANS=64
ENTER_PERF=80;EXIT_PERF=70;ENTER_SAVE=30;EXIT_SAVE=35
VARIANT=sys.argv[1] if len(sys.argv)>1 else 'orig'
FIXED=VARIANT=='fixed'
def scale(avg):
    return (avg*100)//255 if FIXED else (avg*100)>>8
class Sim:
    def __init__(self):
        self.window=[0]*WINDOW_N;self.sum=0;self.wl=0;self.wr=0
        self.state=S_STABLE;self.cur=1;self.cool=COOLDOWN
        self.busy=0;self.done=0;self.cnt=0
    def tstate(self):
        wl=self.wl;cur=self.cur;ts=cur
        if wl>=ENTER_PERF:ts=2
        elif THRESH_LOW<=wl<=THRESH_HIGH:ts=1
        elif wl<=ENTER_SAVE:ts=0
        elif cur==2 and wl<EXIT_PERF:ts=1
        elif cur==0 and wl>EXIT_SAVE:ts=1
        return ts
    def comb(self):
        cur=self.cur;ts=self.tstate();st=self.state;nxt=st
        volt=VNOM if cur==2 else VMID if cur==1 else VMIN
        clk=DPERF if cur==2 else DBAL if cur==1 else DSAVE
        drp=0;i2c=0;cd=(self.cool==0)
        if st==S_STABLE:
            if not cd:nxt=S_STABLE
            elif ts>cur:nxt=S_VOLTAGE_UP
            elif ts<cur:nxt=S_CLOCK_DOWN
        elif st==S_VOLTAGE_UP:
            volt=VNOM if ts==2 else VMID;i2c=1;nxt=S_WAIT_I2C_UP
        elif st==S_WAIT_I2C_UP:
            volt=VNOM if ts==2 else VMID;nxt=S_CLOCK_UP if self.done else S_WAIT_I2C_UP
        elif st==S_CLOCK_UP:
            clk=DPERF if ts==2 else DBAL;drp=1;nxt=S_STABLE
        elif st==S_CLOCK_DOWN:
            clk=DSAVE if ts==0 else DBAL;drp=1
            nxt=S_VOLTAGE_DOWN if FIXED else (S_VOLTAGE_DOWN if ts==0 else S_STABLE)
        elif st==S_VOLTAGE_DOWN:
            volt=VMIN if ts==0 else VMID;i2c=1;nxt=S_WAIT_I2C_DOWN
        elif st==S_WAIT_I2C_DOWN:
            volt=VMIN if ts==0 else VMID;nxt=S_STABLE if self.done else S_WAIT_I2C_DOWN
        else:nxt=S_STABLE
        return nxt,volt,clk,drp,i2c,ts
    def step(self,workload,rst=0):
        avg=self.sum//WINDOW_N
        nxt,volt,clk,drp,i2c,ts=self.comb()
        out=dict(state=self.state,cur=self.cur,ts=ts,wl=self.wl,volt=volt,clk=clk,drp=drp,i2c=i2c)
        if rst:
            self.window=[0]*WINDOW_N;self.sum=0;self.wl=0;self.wr=0
            self.state=S_STABLE;self.cur=1;self.cool=COOLDOWN;self.busy=0;self.done=0;self.cnt=0
            return out
        if FIXED:
            oldest=self.window[self.wr];nw=list(self.window);nw[self.wr]=workload
            nwr=0 if self.wr==WINDOW_N-1 else self.wr+1;nsum=self.sum-oldest+workload
        else:
            oldest=self.window[WINDOW_N-1];nw=[0]*WINDOW_N
            for i in range(WINDOW_N-1,0,-1):nw[i]=self.window[i-1]
            nw[0]=workload;nwr=0;nsum=self.sum-oldest+workload
        nlvl=scale(avg)
        nstate=nxt;ncur=self.cur
        if self.state==S_CLOCK_UP:ncur=ts
        elif self.state==S_WAIT_I2C_DOWN and self.done:ncur=ts
        if self.state!=S_STABLE and nxt==S_STABLE:ncool=COOLDOWN
        elif self.cool!=0:ncool=self.cool-1
        else:ncool=0
        if i2c and not self.busy:nbusy,ndone,ncnt=1,0,TRANS-1
        elif self.busy:
            if self.cnt==0:nbusy,ndone,ncnt=0,1,0
            else:nbusy,ndone,ncnt=1,self.done,self.cnt-1
        else:nbusy,ndone,ncnt=0,0,self.cnt
        self.window=nw;self.sum=nsum;self.wl=nlvl;self.wr=nwr
        self.state=nstate;self.cur=ncur;self.cool=ncool
        self.busy=nbusy;self.done=ndone;self.cnt=ncnt
        return out
def run():
    sim=Sim();log=[]
    def go(w,n,rst=0):
        for _ in range(n):log.append(sim.step(w,rst))
    go(0,20,1);go(0,50);go(20,600);go(230,600);go(128,600);go(25,600);go(25,500)
    print(f"=== VARIANT={VARIANT} ===")
    b=[70,670,1270,1870,2470]
    names=["Phase1 wl=20  expect PowerSave(0)","Phase2 wl=230 expect Performance(2)",
           "Phase3 wl=128 expect Balanced(1)","Phase4 wl=25  expect PowerSave(0)"]
    for i,nm in enumerate(names):
        idx=b[i+1]-1
        print(f"  {nm}: GOT power_state={log[idx]['cur']} ({PNAME[log[idx]['cur']]})  wl_level={log[idx]['wl']}")
    print(f"  max workload_level over run = {max(r['wl'] for r in log)}  (at full input 255 -> {scale(255)})")
    print("  --- ordering of voltage(I2C) vs clock(DRP) events ---")
    ev=[]
    for c,r in enumerate(log):
        if r['i2c']: ev.append(('I2C',c))
        if r['drp']: ev.append(('DRP',c))
    col=[]
    for e in ev:
        if col and col[-1][0]==e[0] and e[1]-col[-1][1]<=2: continue
        col.append(e)
    for e in col:
        print(f"    cycle {e[1]:4d}: {'voltage cmd (I2C)' if e[0]=='I2C' else 'clock change (DRP)'}")
run()
