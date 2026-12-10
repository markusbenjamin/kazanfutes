// Reserved SVG hooks. Missing elements are expected until the drawing is ready.
const BOILER_POWER_DISPLAYS = [
    { number: 1, source: 'boiler_1_plug', marker: 'boiler1_marker' },
    { number: 2, source: 'boiler_2_plug', marker: 'boiler2_marker' }
];
const BOILER_POWER_FRESH_SECONDS = 180;

function freshBoilerPower(reading, now = typeof dashboardNow === 'function' ? dashboardNow() : new Date()) {
    if (reading?.reachable !== true || !Number.isFinite(reading.power_w) || reading.power_w < 0) return null;
    if (typeof reading.timestamp !== 'string') return null;
    const observed = dateFromTimestamp(reading.timestamp);
    const age = (now - observed) / 1000;
    return Number.isFinite(age) && age >= -30 && age <= BOILER_POWER_FRESH_SECONDS ? reading.power_w : null;
}

function initializeBoilerPowerMarkers() {
    // SVG child paths can override the group's stroke with their own inline styles.
    d3.selectAll('#boiler_cord, #boiler_cord *').style('stroke', '#00cc00').style('stroke-opacity', '1');
    BOILER_POWER_DISPLAYS.forEach(display => {
        if (d3.select('#' + display.marker).empty()) return;
        d3.select('#' + display.marker).style('pointer-events', 'all');
        d3.select('#' + display.marker + '_border')
            .style('stroke', 'black').style('fill', 'black').style('fill-opacity', '1');
    });
    updateBoilerPowerMarkers();
}

function updateBoilerPowerMarkers(readings = {}) {
    BOILER_POWER_DISPLAYS.forEach(display => {
        if (d3.select('#' + display.marker).empty()) return;
        const box = getBBoxDrawingDimensions(display.marker);
        const power = freshBoilerPower(readings?.[display.source]);
        d3.selectAll('.' + display.marker + '-content').remove();
        const parts = [
            { text: display.number + '|', x: 0.05, size: 4.5 },
            { text: power === null ? '—' : String(Math.round(power)), x: 0.42, size: 4.5 },
            { text: 'W', x: 0.86, size: 2.25 }
        ];
        parts.forEach(part => {
            const text = d3.select('#drawing').append('text')
                .attr('class', display.marker + '-content clickthrough')
                .attr('x', box.x + box.w * part.x).attr('y', box.y + box.h * 0.8)
                .style('font-family', dashboardFont).style('font-size', part.size + 'px')
                .text(part.text);
            if (part.x === 0.05 || part.x === 0.42) {
                const width = text.node().getComputedTextLength();
                const available = box.w * (part.x === 0.05 ? 0.32 : 0.4);
                if (width > available) text.style('font-size', part.size * available / width + 'px');
            }
        });
    });
}

function registerBoilerPowerPlots(mapping) {
    BOILER_POWER_DISPLAYS.forEach(display => {
        mapping[display.marker] = {
            title: 'boiler_power', boilerNumber: display.number, boilerSource: display.source,
            types: [display.source + '_power', 'boiler_commands'],
            day: dayStamp(new Date(), dayDataNotAvailable, dataWaitTime), conditionals: []
        };
    });
}

function splitBoilerPowerSegments(readings) {
    const segments = [];
    let segment = [];
    const finish = () => { if (segment.length) segments.push(segment); segment = []; };
    readings.forEach(reading => {
        if (!Number.isFinite(reading.power_w) || reading.power_w < 0 || !Number.isFinite(reading.h_of_day_frac)) {
            finish();
            return;
        }
        segment.push(reading);
    });
    finish();
    return joinLivePlotTail(segments);
}

function boilerCommandPeriods(commands, lower, upper) {
    const periods = [];
    for (let index = 0; index < commands.length - 1; index++) {
        const start = commands[index];
        const end = commands[index + 1];
        if (start.command_on !== 1 || !Number.isFinite(start.h_of_day_frac) || !Number.isFinite(end.h_of_day_frac)) continue;
        if (end.h_of_day_frac <= start.h_of_day_frac) continue;
        periods.push({ x1: start.h_of_day_frac, x2: end.h_of_day_frac, y1: lower, y2: upper,
            fill: 'rgba(255,0,0,0.025)', stroke: 'none', strokeWeight: 0, dashed: false });
    }
    return periods;
}

function boilerElectricalPowerPlotStyle() {
    return {...electricalPowerPlotStyle(), thickness: '.5'};
}

function drawBoilerPowerCurves(segments, common, color = common.plotStyle.col, tooltip = '') {
    segments.forEach((segment, index) => {
        const last = index === segments.length - 1;
        drawPlot(segment, { ...common,
            background: { show: false }, axes: { left: false, bottom: false }, plotLabel: '', showLockLabel: false,
            plotStyle: {...common.plotStyle, col: color}, curveTooltip: tooltip,
            curveEndText: { show: last, fontSize: 6, text: Math.round(segment.at(-1).power_w) + ' W',
                col: color, xOffset: 3, yOffset: 1.75 }
        });
    });
}

function drawBoilerPowerPlot(data, setting) {
    const readings = data[setting.boilerSource + '_power'] || [];
    const segments = splitBoilerPowerSegments(readings);
    const measured = segments.flat();
    const {range,tickStep} = positivePlotRange(measured.map(item => item.power_w));
    const common = {
        parentId: 'graph', smoothing: { bottom: 0, left: 0 },
        margins: { top: .1, right: .03, bottom: .15, left: .1 },
        domain: { bottom: [0, 24], left: range },
        dataKeys: { bottom: 'h_of_day_frac', left: 'power_w' },
        axesLabel: { bottom: 'óra', left: 'teljesítmény (W)' },
        tickVals: { left: d3.range(range[0], range[1] + tickStep / 2, tickStep) },
        plotStyle: boilerElectricalPowerPlotStyle(), segment: { do: false }, curveEndText: { show: false },
        plotLabel: setting.boilerNumber + '. kazán ' + (setting.day === dayStamp() ? 'mai' : 'napi') + ' villamos teljesítménye'
    };
    drawPlot([], { ...common, rects: { when: 'before', list: boilerCommandPeriods(data.boiler_commands || [], range[0], range[1]) } });
    drawBoilerPowerCurves(segments, common);
}
