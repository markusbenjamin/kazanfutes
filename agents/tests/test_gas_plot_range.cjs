const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const calls=[];
const context=require('./dashboard_test_context.cjs')({
    d3:{range:(start,end,step)=>Array.from({length:Math.max(0,Math.ceil((end-start)/step))},(_,i)=>start+i*step)},
    mainGraphSetting:{day:'2026-12-09'},dayStamp:()=>'2026-12-09',range:null,
    extractHeatingPeriodsFromHeatingState:()=>[{x1:1,x2:2}],
    drawPlot:(rows,options)=>calls.push({rows,options})
});
vm.runInContext(fs.readFileSync('docs/cycle_heat_plots.js','utf8'),context);
const source=fs.readFileSync('docs/data.js','utf8');
vm.runInContext(source.slice(source.indexOf('function gasPlotRange('),source.indexOf('function drawMainGraph(')),context);
const gasCase=source.slice(source.indexOf('                case "gas_usage":'),source.indexOf('                case "pumps_power":'));
function plot(values) {
    calls.length=0;
    context.graphData={gas_usage:values.map((value,index)=>({h_of_day_frac:index/60,burn_rate_in_m3_per_h:value})),heating_state:[]};
    vm.runInContext('switch("gas_usage"){'+gasCase+'}',context);
    assert.equal(calls.length,2);
    assert.deepEqual(JSON.parse(JSON.stringify(calls[0].options.domain)),JSON.parse(JSON.stringify(calls[1].options.domain)),
        'raw and smoothed curves must share the same scale');
    assert.deepEqual(Array.from(calls[0].options.tickVals.left),Array.from(calls[1].options.tickVals.left),
        'the overlaid axes must have identical ticks');
    for(const period of calls[0].options.rects.list) {
        assert.equal(period.y1,calls[0].options.domain.left[0]);
        assert.equal(period.y2,calls[0].options.domain.left[1]);
    }
    return calls[0].options;
}
for(const values of [[],[0],[1,3.8,7],[10],[null,NaN,Infinity,-5,'12']]) {
    const options=plot(values);
    assert.deepEqual(Array.from(options.domain.left),[0,10]);
    assert.deepEqual(Array.from(options.tickVals.left),[0,1,2,3,4,5,6,7,8,9,10]);
}
for(const peak of [10.01,12.5,23,127]) {
    const options=plot([2,peak,3]);
    assert.equal(options.domain.left[0],0);
    assert.ok(options.domain.left[1]>peak,'expand with room above the maximum');
    assert.equal(options.tickVals.left.at(-1),options.domain.left[1]);
    assert.ok(options.tickVals.left.length<=11,'expanded ranges keep a readable number of ticks');
}
plot([20]);
assert.deepEqual(Array.from(plot([2]).domain.left),[0,10],'switching to a low-usage day restores the default scale');
context.readings=[{h_of_day_frac:-1,burn_rate_in_m3_per_h:5000},
    {h_of_day_frac:1,burn_rate_in_m3_per_h:8},{h_of_day_frac:25,burn_rate_in_m3_per_h:5000}];
const before=JSON.stringify(context.readings);
assert.deepEqual(Array.from(vm.runInContext('gasPlotRange(readings).range',context)),[0,10],
    'off-screen context cannot stretch the visible day');
assert.equal(JSON.stringify(context.readings),before);
console.log('Gas scale passed: 0–10 default, adaptive range/ticks, matching overlays, shaded periods, day changes and off-screen/invalid inputs.');
