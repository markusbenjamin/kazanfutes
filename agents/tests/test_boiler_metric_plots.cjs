const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const source = fs.readFileSync(path.resolve(__dirname,'../../docs/data.js'),'utf8');
const draws = [], requests = [], barDraws = [], titleTexts = [];
const context = require('./dashboard_test_context.cjs')({Number, Math, Date, Object, Map,
    dayStamp: () => '2026-10-27', getFractionalHourOfDay: () => 12, isMobile:false, dashboardFont:'Consolas', mainGraphSetting: {}, mainGraphContentLocked: false,
    elementToMainGraphSettingMapping: {boiler_body: {title: 'heating_state', day: '2026-10-27'}},
    drawMainGraph: data => requests.push(data), drawPlot: (rows, options) => {draws.push({rows, options});
        return {plotElement:{append(){return this;},attr(){return this;},style(){return this;},text(value){titleTexts.push(value);return this;}},plotDims:{w:200,h:100}};}, drawPlotTitleSelector() {},
    navigateMainPlotDay() {}, d3: {range: (start,end,step) => Array.from({length: Math.ceil((end-start)/step)},(_,i) => start+i*step)}});
for (const file of ['cycle_heat_plots','boiler_demand_bars','boiler_power','boiler_metric_plots'])
    vm.runInContext(fs.readFileSync(path.resolve(__dirname,'../../docs/'+file+'.js'),'utf8'),context);
context.drawBoilerDemandBars = (area, rows, metric, range) => barDraws.push({rows,metric,range});
context.drawPlotTitleSelector = () => {};
vm.runInContext(source.slice(source.indexOf('function extractHeatingPeriodsFromHeatingState('),
    source.indexOf('function convertTimestamps(')),context);
const evaluate = code => JSON.parse(JSON.stringify(vm.runInContext(code,context)));
context.event = {ctrlKey: false, preventDefault() {}};
assert.equal(evaluate("openBoilerMetricPlot(event,'boiler_body')"),false);
context.event.ctrlKey = true;
assert.equal(evaluate("openBoilerMetricPlot(event,'Room')"),false);
assert.equal(evaluate("openBoilerMetricPlot(event,'boiler_body')"),true);
assert.equal(context.mainGraphSetting.title,'boiler_metrics');
assert.deepEqual(evaluate('mainGraphSetting.types'),['heating_state','heating_demand']);
context.mainGraphSetting.day = '2026-10-26';
vm.runInContext("selectBoilerMetricPlot('temperature')",context);
assert.equal(context.mainGraphSetting.day,'2026-10-26');
assert.ok(context.mainGraphSetting.types.includes('heating_state'));
assert.equal(context.mainGraphSetting.types.length,5);
context.event.altKey = true;
assert.equal(evaluate("openBoilerMetricPlot(event,'boiler_body')"),false,'Alt keeps the KPI binding');
assert.equal(evaluate('boilerEnabledCycles([])'),null);
context.states = [{h_of_day_frac:0,cycle_states: {1:0,2:0,3:0,4:0}}, {h_of_day_frac:1,cycle_states: {1:1,2:0,3:1,4:0}},
    {h_of_day_frac:2,cycle_states: {1:0,2:0,3:0,4:0}}];
assert.deepEqual(evaluate('boilerEnabledCycles(states)'),[1,3]);
assert.deepEqual(evaluate('boilerEnabledCycles(states.slice(0,1))'),[]);
context.data = {heating_state: context.states,
    cycle_1_water_temps: [{h_of_day_frac:1,water_temp:60,return_temp:40},{h_of_day_frac:1.02,water_temp:62,return_temp:null}],
    cycle_3_water_temps: [{h_of_day_frac:1,water_temp:50,return_temp:30},{h_of_day_frac:1.04,water_temp:54,return_temp:34}],
    cycle_2_water_temps: [{h_of_day_frac:1,water_temp:99,return_temp:99}]};
const average = evaluate('boilerAverageWaterTemperatures(data,boilerEnabledCycles(data.heating_state))');
assert.deepEqual(average[0],{h_of_day_frac:1,water_temp:55,return_temp:35});
assert.equal(average[1].water_temp,56);
assert.equal(average[1].return_temp,null,'missing return does not invalidate supply');
assert.equal(average[2].water_temp,58);
assert.equal(average[2].return_temp,null,'explicit missing return does not reuse an older valid reading');
assert.deepEqual(evaluate('boilerAverageWaterTemperatures(data,[])'),[]);
context.data.cycle_3_water_temps.push({h_of_day_frac:2,water_temp:55,return_temp:35});
assert.equal(evaluate('boilerAverageWaterTemperatures(data,[1,3]).at(-1).water_temp'),null,'stale active member cannot silently disappear from the mean');
assert.equal(evaluate('boilerAverageWaterTemperatures(data,[1,4])[0].water_temp'),null,'missing enabled circuit is not a partial average');
draws.length = 0;
vm.runInContext("drawBoilerMetricPlot(data,createBoilerMetricPlotSetting('2026-10-26','temperature'))",context);
assert.equal(draws[0].options.plotLabelTabs.choices.length,4);
assert.equal(draws[0].options.plotLabelTabs.prefix,'','heading is separate from metric selectors');
assert.ok(titleTexts.includes('kazán részletes adatok'));
assert.equal(draws[0].options.rects.when,'before');
assert.equal(draws[0].options.rects.list.length,2,'overlapping cycle-on backgrounds stack like on the gas plot');
assert.ok(draws[0].options.rects.list.every(rect => rect.x1===1 && rect.x2===2 &&
    rect.y1===draws[0].options.domain.left[0] && rect.y2===draws[0].options.domain.left[1] &&
    rect.fill==='rgba(255,0,0,0.05)' && rect.stroke==='rgba(255,0,0,0)' && !rect.dashed));
assert.deepEqual(Array.from(draws[0].options.plotLabelTabs.choices,choice=>choice.label),
    ['instant hőigény','leadott fűtőtelj.','átlagos fűtővíz hőm.','villamos telj.']);
assert.ok(draws.some(draw => draw.options.curveTooltip === 'előremenő'));
assert.ok(draws.some(draw => draw.options.curveTooltip === 'visszatérő' && draw.options.plotStyle.col === 'rgb(0,40,150)'));
assert.ok(draws.filter(draw=>draw.options.background?.show===false).some(draw=>draw.options.curveEndText.show));
assert.ok(draws.slice(1).every(draw=>!draw.options.rects),'temperature curves do not duplicate the background');
draws.length = 0;
context.demand = {heating_state:context.states,heating_demand: [{h_of_day_frac:1,demand_kw:0},{h_of_day_frac:1.01,demand_kw:null},
    {h_of_day_frac:1.02,demand_kw:12.25}]};
vm.runInContext("drawBoilerMetricPlot(demand,createBoilerMetricPlotSetting('2026-10-26','demand'))",context);
assert.equal(draws.length,1,'demand uses a single foundation with bars, not curves');
assert.equal(barDraws.length,1);
assert.equal(barDraws[0].rows,context.demand.heating_demand,'logged values are passed through unchanged');
assert.equal(barDraws[0].metric.key,'demand_kw');
assert.equal(barDraws[0].metric.unit,'kW');
assert.equal(barDraws[0].metric.color,'rgb(230,130,0)');
assert.equal(barDraws[0].metric.precision,2);
assert.equal(barDraws[0].range,draws[0].options.domain.left);
assert.equal(draws[0].options.rects.list.length,2);
assert.ok(draws[0].options.rects.list.every(rect=>rect.y1===0&&rect.y2===draws[0].options.domain.left[1]));
context.openPeriod = [{h_of_day_frac:8,cycle_states:{1:1,2:0,3:0,4:0}}];
assert.equal(evaluate("boilerHeatingPeriodRects(openPeriod,'2026-10-27',[0,20])[0].x2"),12);
assert.equal(evaluate("boilerHeatingPeriodRects(openPeriod,'2026-10-26',[0,20])[0].x2"),24);
assert.deepEqual(evaluate("boilerHeatingPeriodRects(undefined,'2026-10-26',[0,20])"),[]);
draws.length = 0;
vm.runInContext("drawBoilerMetricPlot({},createBoilerMetricPlotSetting('2026-10-26','temperature'))",context);
assert.equal(draws.length,1);
assert.equal(draws[0].options.emptyMessage,'Az adott napra nincs kapcsolási adat.');

// Historical heatmeter corruption must not allocate millions of SVG axis ticks.
// This return value was logged on circuit 2 at 2026-11-03 20:45:06.
context.d3.range = (start,end,step) => {
    const count = Math.ceil((end-start)/step);
    assert.ok(Number.isFinite(count) && count <= 100, 'water-temperature axes must stay bounded');
    return Array.from({length:count},(_,i)=>start+i*step);
};
context.corrupt = {heating_state:[{h_of_day_frac:0,cycle_states:{1:1,2:1,3:0,4:0}}],
    cycle_1_water_temps:[{h_of_day_frac:1,water_temp:60,return_temp:40},
        {h_of_day_frac:1.01,water_temp:60,return_temp:40},{h_of_day_frac:1.02,water_temp:60,return_temp:40}],
    cycle_2_water_temps:[{h_of_day_frac:1,water_temp:49,return_temp:35},
        {h_of_day_frac:1.01,water_temp:49,return_temp:60044000},
        {h_of_day_frac:1.02,water_temp:49,return_temp:35}]};
const corruptBefore = JSON.stringify(context.corrupt);
draws.length = 0;
vm.runInContext("drawBoilerMetricPlot(corrupt,createBoilerMetricPlotSetting('2026-11-03','temperature'))",context,{timeout:1000});
assert.ok(draws[0].options.domain.left[1] <= 105);
assert.equal(evaluate('boilerAverageWaterTemperatures(corrupt,[1,2])[1].return_temp'),null,
    'reject the corrupt circuit before averaging, not just the resulting mean');
assert.equal(evaluate('boilerAverageWaterTemperatures(corrupt,[1,2])[1].water_temp'),54.5,
    'bad return must not remove valid supply');
assert.equal(draws.filter(draw=>draw.options.curveTooltip==='visszatérő').length,2,
    'bad observations split only the affected curve; later valid readings recover');
assert.equal(JSON.stringify(context.corrupt),corruptBefore,'cached history is not rewritten');
for (const value of [-1,101,60044000,Infinity,NaN,'40',true,null,undefined]) {
    context.corrupt.cycle_2_water_temps[1].return_temp = value;
    assert.equal(evaluate('boilerAverageWaterTemperatures(corrupt,[1,2])[1].return_temp'),null);
}
context.corrupt.cycle_2_water_temps[1].return_temp = 150;
assert.equal(evaluate('boilerAverageWaterTemperatures(corrupt,[1,2])[1].return_temp'),null,
    'even a bad circuit whose diluted mean would be below 100 C stays unknown');
assert.ok(source.includes('if (openBoilerMetricPlot(event, elementId)) return;'));
assert.match(source,/case 'boiler_metrics':\s*drawBoilerMetricPlot/);
assert.match(source,/type === 'heating_demand'/);
console.log('Boiler details passed: demand stream, Ctrl binding, date/metric memory, daily pump-on membership, full-day means, causal alignment, missing data, colours and labels.');

context.mainGraphSetting=evaluate("createBoilerMetricPlotSetting('2026-10-26','temperature')");
vm.runInContext("selectBoilerMetricPlot('electrical')",context);
assert.equal(context.mainGraphSetting.day,'2026-10-26');
assert.equal(context.mainGraphSetting.metric,'electrical');
assert.deepEqual(evaluate('mainGraphSetting.types'),
    ['heating_state','boiler_1_plug_power','boiler_2_plug_power','boiler_commands']);
context.electric={boiler_1_plug_power:[{h_of_day_frac:1,power_w:0},{h_of_day_frac:1.02,power_w:45},
        {h_of_day_frac:2,power_w:null},{h_of_day_frac:3,power_w:75}],
    boiler_2_plug_power:[{h_of_day_frac:1,power_w:150},{h_of_day_frac:2,power_w:0}],
    boiler_commands:[{h_of_day_frac:1,command_on:1},{h_of_day_frac:3,command_on:0}]};
const electricBefore=JSON.stringify(context.electric);
draws.length=0;barDraws.length=0;
vm.runInContext('drawBoilerMetricPlot(electric,mainGraphSetting)',context);
const combined=draws.slice();
assert.equal(combined[0].options.axesLabel.left,'teljesítmény (W)');
assert.equal(combined[0].options.plotDateNavigation.day,'2026-10-26');
assert.equal(combined[0].options.rects.list.length,1,'share executed boiler-on shading');
assert.equal(combined[0].options.rects.list[0].x1,1);
assert.equal(combined[0].options.rects.list[0].x2,3);
assert.ok(combined[0].options.domain.left[1]>=150,'scale both plugs together');
assert.equal(barDraws.length,0,'electrical power remains a curve');
const first=combined.filter(draw=>draw.options.curveTooltip==='1. kazán');
const second=combined.filter(draw=>draw.options.curveTooltip==='2. kazán');
assert.equal(first.length,2,'invalid readings retain standalone breaks');
assert.equal(second.length,1,'logging gaps stay joined');
assert.equal(first[0].options.plotStyle.thickness,'.5');
assert.equal(first[0].options.plotStyle.smoothCurve,false);
assert.equal(first[0].options.plotStyle.stepAfter,true);
assert.notEqual(first[0].options.plotStyle.col,second[0].options.plotStyle.col);
assert.equal(first.at(-1).options.curveEndText.text,'75 W');
assert.equal(second.at(-1).options.curveEndText.text,'0 W');
assert.ok(!first[0].options.curveEndText.show);
draws.length=0;
vm.runInContext("drawBoilerPowerPlot(electric,{boilerNumber:1,boilerSource:'boiler_1_plug',day:'2026-10-26'})",context);
assert.deepEqual(JSON.parse(JSON.stringify(first[0].options.plotStyle)),
    {...JSON.parse(JSON.stringify(draws[1].options.plotStyle)),col:first[0].options.plotStyle.col},
    'standalone style changes only in colour');
assert.deepEqual(first.map(draw=>JSON.parse(JSON.stringify(draw.rows))),
    draws.slice(1).map(draw=>JSON.parse(JSON.stringify(draw.rows))));
assert.equal(JSON.stringify(context.electric),electricBefore);
draws.length=0;
delete context.electric.boiler_2_plug_power;
vm.runInContext('drawBoilerMetricPlot(electric,mainGraphSetting)',context);
assert.ok(draws.some(draw=>draw.options.curveTooltip==='1. kazán'));
assert.ok(!draws.some(draw=>draw.options.curveTooltip==='2. kazán'));
draws.length=0;
vm.runInContext('drawBoilerMetricPlot({},mainGraphSetting)',context);
assert.equal(draws.length,1);
assert.equal(draws[0].options.emptyMessage,'Az adott napra nincs adat.');
assert.equal(evaluate('boilerMetricTabs(mainGraphSetting).columns'),4);
console.log('Boiler electrical details passed: both sources, shared scale/style/shading, distinct colours, zero/missing data, dates and immutable inputs.');
