const fs=require('node:fs'),vm=require('node:vm'),assert=require('node:assert/strict');
const source=fs.readFileSync('docs/data.js','utf8');
const helper=source.slice(source.indexOf('function createRoomRequestMarker('),source.indexOf('function gasPlotRange('));
const drawing=source.slice(source.indexOf('        function drawMarkers() {'),source.indexOf('        if (ops.markers && ops.markers.when == "before")'));
for(const language of ['hu','en']) {
    const nodes=[],bindings=[];
    const context=require('./dashboard_test_context.cjs')({Date,Number,Object,Math,
        window:{location:{search:'?lang='+language}},isMobile:false,mobileViewScaler:1.8,
        getFractionalHourOfDay:date=>date.getHours()+date.getMinutes()/60+date.getSeconds()/3600,
        bottomScale:value=>value*10,leftScale:value=>200-value,
        plotElement:{append(tag){const node={tag,attrs:{},attr(key,value){this.attrs[key]=value;return this;}};
            nodes.push(node);return node;}},
        bindPlotCurveTooltip:(...args)=>bindings.push(args)});
    vm.runInContext(helper+drawing,context);
    const run=code=>JSON.parse(JSON.stringify(vm.runInContext(code,context)));
    context.request={timestamp:'2026-12-09-09-17-42',time:'2026-12-10-23-30-00',duration:'1,5',set_temp:'21.5'};
    const before=JSON.stringify(context.request);
    const marker=run('createRoomRequestMarker(request)');
    assert.equal(marker.pos,23.5);
    assert.equal(marker.h,21.5,'preserve fractional requested temperatures');
    assert.equal(JSON.stringify(context.request),before);
    const labels=language==='hu'?['Beküldve:','Kezdés:','Vége:','Kért hőmérséklet:']
        :['Submitted:','From:','To:','Set temperature:'];
    assert.deepEqual(marker.tooltip.split('\n'),[
        labels[0]+' 2026-12-09 09:17:42',labels[1]+' 2026-12-10 23:30',
        labels[2]+' 2026-12-11 01:00',labels[3]+' 21.5 °C']);
    context.request.time='2026-12-10-00-00-00';
    context.marker=run('createRoomRequestMarker(request)');
    context.ops={domain:{left:[10,25]},markers:{list:[context.marker],col:'yellow',thickness:1.5,dashed:true,dashing:'6,3',endCap:true,endCapSize:2}};
    vm.runInContext('drawMarkers()',context);
    assert.equal(nodes.length,2);
    assert.equal(nodes[0].attrs.x1,0,'midnight markers must be positioned at zero');
    assert.equal(nodes[0].attrs.x2,0);
    assert.equal(nodes[1].attrs.cx,0);
    assert.equal(nodes[0].attrs['stroke-dasharray'],'6,3','keep the visible marker styling');
    assert.equal(bindings.length,2,'both the dashed line and its endpoint have a tooltip');
    assert.equal(bindings[0][1],context.marker.tooltip);
    assert.equal(bindings[1][1],context.marker.tooltip);
    assert.equal(bindings[0][2],7);
    assert.equal(bindings[1][3],false,'the existing dot is its own hover target');
    for(const bad of [{},{time:'bad',set_temp:20},{time:'2026-12-10-00-00-00',set_temp:null},
        {time:'2026-12-10-00-00-00',set_temp:true}]) {
        context.bad=bad;
        assert.equal(run('createRoomRequestMarker(bad)'),null);
    }
    context.request.duration=null;
    assert.ok(run('createRoomRequestMarker(request)').tooltip.includes(labels[2]+' —'),'missing duration does not invent an end time');
}
assert.match(source,/const marker = createRoomRequestMarker\(request\)/,'room plots use the tooltip-bearing marker');
console.log('Request marker tooltips passed: both languages, actual submission/start/end/setpoint, fractional hours/temperatures, midnight positioning, line/dot targets and missing metadata.');
