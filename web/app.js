/* Leaflet navigation UI. Route computation is owned by server.py. */
const ACTIVE_NETWORK_DATASET = 'guangdong';
const initialMapStatus = document.getElementById('mapStatus');
if (initialMapStatus) initialMapStatus.textContent = '地图初始化中…';
const map = L.map('map', { zoomControl: true, preferCanvas: true }).setView([23.38, 113.50], 8);

const basemapLoadState = {
  phase: 'initializing',
  loaded: 0,
  errors: 0,
  style: null
};

function setMapLoadingStatus(message) {
  const element = document.getElementById('mapStatus');
  if (element) element.textContent = message;
}

function resetBasemapLoadState(style) {
  basemapLoadState.phase = 'loading';
  basemapLoadState.loaded = 0;
  basemapLoadState.errors = 0;
  basemapLoadState.style = style;
  setMapLoadingStatus('底图加载中…');
}

function watchBasemapLayer(layer, style) {
  layer.on('tileloadstart', () => {
    if (style !== activeBasemap) return;
    if (basemapLoadState.phase !== 'loading') {
      resetBasemapLoadState(style);
    }
    setMapLoadingStatus(`底图加载中 · 已加载 ${basemapLoadState.loaded} 块`);
  });
  layer.on('tileload', () => {
    if (style !== activeBasemap) return;
    basemapLoadState.loaded += 1;
    if (basemapLoadState.phase === 'loading') {
      setMapLoadingStatus(`底图加载中 · 已加载 ${basemapLoadState.loaded} 块`);
    }
  });
  layer.on('tileerror', () => {
    if (style !== activeBasemap) return;
    basemapLoadState.errors += 1;
    basemapLoadState.phase = 'failed';
    setMapLoadingStatus(`底图加载失败 · ${basemapLoadState.errors} 块瓦片不可用`);
  });
  layer.on('load', () => {
    if (style !== activeBasemap) return;
    if (basemapLoadState.errors > 0) {
      basemapLoadState.phase = 'failed';
      setMapLoadingStatus(`底图加载失败 · ${basemapLoadState.errors} 块瓦片不可用`);
      return;
    }
    basemapLoadState.phase = 'complete';
    setMapLoadingStatus(`底图加载完成 · 共 ${basemapLoadState.loaded} 块`);
  });
  return layer;
}

const basemapLayers = {
  osmde: watchBasemapLayer(L.tileLayer('https://{s}.tile.openstreetmap.de/{z}/{x}/{y}.png', {
    maxZoom: 19,
    attribution: '&copy; OpenStreetMap contributors'
  }), 'osmde'),
  esri: watchBasemapLayer(L.tileLayer('https://server.arcgisonline.com/ArcGIS/rest/services/World_Street_Map/MapServer/tile/{z}/{y}/{x}', {
    maxZoom: 19,
    attribution: 'Tiles &copy; Esri'
  }), 'esri'),
  osm: watchBasemapLayer(L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {
    maxZoom: 19,
    attribution: '&copy; OpenStreetMap contributors'
  }), 'osm'),
  hot: watchBasemapLayer(L.tileLayer('https://{s}.tile.openstreetmap.fr/hot/{z}/{x}/{y}.png', {
    maxZoom: 19,
    attribution: '&copy; OpenStreetMap contributors, Tiles style by HOT'
  }), 'hot'),
  baidu: watchBasemapLayer(L.tileLayer('https://maponline{s}.bdimg.com/tile/?qt=tile&x={x}&y={y}&z={z}&styles=pl&scaler=1', {
    subdomains: ['0', '1', '2', '3'],
    maxZoom: 19,
    attribution: '&copy; 百度地图'
  }), 'baidu')
};
let activeBasemap = 'osmde';
resetBasemapLoadState(activeBasemap);
basemapLayers[activeBasemap].addTo(map);
L.control.scale({ position: 'bottomleft', imperial: false, metric: true, maxWidth: 120 }).addTo(map);

const backendNodes = {};
const layers = { route: L.layerGroup().addTo(map), routeMotion: L.layerGroup().addTo(map), search: L.layerGroup().addTo(map), searchFrontier: L.layerGroup().addTo(map), endpoints: L.layerGroup().addTo(map), driveBubble: L.layerGroup().addTo(map), vehicle: L.layerGroup().addTo(map), multiRoute: L.layerGroup().addTo(map), multiRouteDiff: L.layerGroup().addTo(map), externalRoute: L.layerGroup().addTo(map), traffic: L.layerGroup(), customTraffic: L.layerGroup(), chPreprocess: L.layerGroup() };
let startKey = null;
let endKey = null;
let startCoords = null;
let endCoords = null;
let activeRoute = [];
let activeRouteSource = 'single';
let activeRouteEdges = [];
let activeRouteEnergy = null;
let customTrafficEvents = [];
let lastTrafficDiagnostics = null;
let busy = false;
let animationToken = 0;
let clickSelectStart = true;
let vehicleMarker = null;
let leftPanelCollapsed = false;
let rightPanelCollapsed = false;
let lastSearchStats = { expanded: 0, elapsed: 0 };
let routeHistory = [];
let routeSequence = 0;
let activeRouteHistoryItem = null;
let routeSummaryCollapsed = false;
let navigationPanelOpen = false;
let activeStage = 'plan';
let lastNonAlgorithmStage = 'plan';
let routeMotionToken = 0;
let networkContrast = true;
let externalRouteRunId = 0;
let lastExternalRouteResult = null;
let externalRouteResults = [];
const selectedExternalProviders = new Set();
let multiRouteRunSequence = 0;
let activeMultiRouteRunId = null;
let multiRouteAbortController = null;
let multiRouteCandidates = [];
let selectedMultiRouteIndex = -1;
let multiRouteServerMs = null;
let dockPageState = 'summary';
const MULTI_ROUTE_COLORS = ['#d79a45', '#4d91a4', '#8872ad', '#d56255'];
let trafficRunSequence = 0;
let activeTrafficRunId = null;
let trafficScenarioState = null;
let trafficAbortController = null;
const closedTrafficEdges = new Set();
let driveState = null;
let vehicleLastPosition = null;
let vehicleLastEdgeIndex = 0;
let rerouteRunSequence = 0;
let activeRerouteRunId = null;
// A4 导航固定使用广东省数据；浏览器只按区域请求，用户不需要管理底层路网文件。
const SERVER_ROUTE_URL = '/api/route';
const EXTERNAL_ROUTE_URL = '/api/external-routes';

const $ = (id) => document.getElementById(id);
const delay = (ms) => new Promise(resolve => setTimeout(resolve, ms));
const point = (key) => backendNodes[key] || null;
const latLngs = (ids) => ids.map(id => point(id));
const setText = (id, value) => { const element = $(id); if (element) element.textContent = value; };
const setFieldValue = (id, value) => { $(id).value = value; };
const ROUTE_HISTORY_LIMIT = 8;

const chMapReplayState = { enabled: false, fitted: false, events: [], nodes: {}, index: 0 };
function chReplayPoint(nodeId, fallbackPoint = null) {
  const value = chMapReplayState.nodes[String(nodeId)] || fallbackPoint || {};
  const lat = Number(value.lat);
  const lon = Number(value.lon);
  return Number.isFinite(lat) && Number.isFinite(lon) ? [lat, lon] : null;
}
function renderChReplayMap() {
  if (!chMapReplayState.enabled) return;
  layers.chPreprocess.clearLayers();
  const events = chMapReplayState.events;
  const index = Math.min(chMapReplayState.index, Math.max(0, events.length - 1));
  events.slice(index + 1).forEach((event) => {
    const pending = event.contracted_node || {};
    const position = chReplayPoint(pending.id ?? pending, pending);
    if (!position) return;
    L.circleMarker(position, {
      radius: 4.5,
      color: '#d5edf2',
      weight: 1.5,
      fillColor: '#62a9bc',
      fillOpacity: .88,
      interactive: false
    }).addTo(layers.chPreprocess);
  });
  events.slice(0, index + 1).forEach((event, eventIndex) => {
    const contracted = event.contracted_node || {};
    const id = contracted.id ?? contracted;
    const position = chReplayPoint(id, contracted);
    if (!position) return;
    const isCurrent = eventIndex === index;
    L.circleMarker(position, {
      radius: isCurrent ? 7 : 3.5,
      color: isCurrent ? '#f3e4bd' : '#456c59',
      weight: isCurrent ? 2 : 1,
      fillColor: isCurrent ? '#d95f50' : '#8bb58e',
      fillOpacity: isCurrent ? .98 : .62,
      interactive: false
    }).addTo(layers.chPreprocess);
  });
  const current = events[index];
  (current?.shortcuts_added || []).forEach((shortcut) => {
    const from = chReplayPoint(shortcut.from_id, shortcut.from);
    const to = chReplayPoint(shortcut.to_id, shortcut.to);
    if (!from || !to) return;
    L.polyline([from, to], { color: '#d9a441', weight: 2, opacity: .8, dashArray: '5 4', interactive: false }).addTo(layers.chPreprocess);
  });
}
function mountChReplayMap(payload) {
  chMapReplayState.events = Array.isArray(payload?.events) ? payload.events : [];
  chMapReplayState.nodes = payload?.nodes || {};
  chMapReplayState.index = 0;
  chMapReplayState.fitted = false;
  if (chMapReplayState.enabled) renderChReplayMap();
}
function toggleChReplayMap() {
  chMapReplayState.enabled = !chMapReplayState.enabled;
  if (!chMapReplayState.enabled) {
    layers.chPreprocess.clearLayers();
    return false;
  }
  layers.chPreprocess.addTo(map);
  if (!chMapReplayState.fitted) {
    const points = chMapReplayState.events.map((event) => {
      const contracted = event.contracted_node || {};
      return chReplayPoint(contracted.id ?? contracted, contracted);
    }).filter(Boolean);
    if (points.length > 1) map.fitBounds(L.latLngBounds(points), { padding: [70, 70], maxZoom: 11, animate: true });
    chMapReplayState.fitted = true;
  }
  renderChReplayMap();
  return true;
}
window.G4ChMapReplay = {
  mount: mountChReplayMap,
  setIndex: (index) => { chMapReplayState.index = Number(index) || 0; renderChReplayMap(); },
  toggle: toggleChReplayMap,
  isEnabled: () => chMapReplayState.enabled,
  clear: () => { chMapReplayState.enabled = false; layers.chPreprocess.clearLayers(); }
};
const skinDefinitions = {
  rose: { label: '茶玫乌木' },
  sage: { label: '浮光秋金' },
  lavender: { label: '海盐葡萄' },
  coast: { label: '美式复古' }
};
function refreshMapSize() { map.invalidateSize({ pan: false, debounceMoveend: true }); }
window.addEventListener('resize', refreshMapSize);
const EARTH_RADIUS_M = 6371008.8;
const ROAD_GRID_SIZE = 0.01;

function geographicDistance(a, b) {
  const lat1 = a[0] * Math.PI / 180;
  const lat2 = b[0] * Math.PI / 180;
  const deltaLat = (b[0] - a[0]) * Math.PI / 180;
  const deltaLng = (b[1] - a[1]) * Math.PI / 180;
  const haversine = Math.sin(deltaLat / 2) ** 2 + Math.cos(lat1) * Math.cos(lat2) * Math.sin(deltaLng / 2) ** 2;
  return 2 * EARTH_RADIUS_M * Math.atan2(Math.sqrt(haversine), Math.sqrt(1 - haversine));
}

function syncNetworkDisplay() {
  map.getContainer().classList.toggle('network-focus', networkContrast);
}

function routeSegmentDistances(ids) {
  return ids.slice(0, -1).map((id, index) => activeRouteEdges[index]?.distance ?? geographicDistance(point(id), point(ids[index + 1])));
}

function routeDistance(ids) { return routeSegmentDistances(ids).reduce((total, distance) => total + distance, 0); }

function edgeEstimatedSeconds(edge) {
  // Multi-route candidates expose estimated_time_s (the value shown on the
  // candidate card). Legacy /api/route edges expose travel_time_s separate
  // from signal_wait_s. Prefer estimated_time_s so card, summary, GPX and
  // animation all use the same ETA.
  const direct = Number(edge?.estimated_time_s ?? edge?.effective_travel_time_s);
  if (Number.isFinite(direct) && direct >= 0) return direct;
  const travel = Number(edge?.travel_time_s);
  const wait = Number(edge?.signal_wait_s ?? 0);
  if (Number.isFinite(travel) && travel >= 0) return travel + (Number.isFinite(wait) ? wait : 0);
  return NaN;
}

function routeEstimatedTimeSeconds() {
  const times = (activeRouteEdges || [])
    .map((edge) => edgeEstimatedSeconds(edge))
    .filter(Number.isFinite);
  if (times.length) return times.reduce((total, value) => total + value, 0);
  return routeDistance(activeRoute) / (60 / 3.6);
}

function routeSegmentLabel(from, to, edge) {
  if (edge?.name) return edge.name;
  return '道路';
}

function formatNodeId(key) {
  if (String(key).startsWith('osm:')) return `OSM-${String(key).slice(4)}`;
  return key.replace(/^([A-Z]+)(\d+)$/, (_, prefix, digits) => `${prefix}-${digits.padStart(2, '0')}`);
}

function nodeLabel(key) {
  return formatNodeId(key);
}

function escapeHtml(value) {
  return String(value).replace(/[&<>'"]/g, (character) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', "'": '&#39;', '"': '&quot;' })[character]);
}

function updateAltEndpoints() {
  const format = (coords) => Array.isArray(coords) && coords.length === 2
    ? `${Number(coords[0]).toFixed(4)}, ${Number(coords[1]).toFixed(4)}`
    : '未设置';
  const target = $('altEndpoints');
  if (target) target.innerHTML = `<span><b>起点</b>${escapeHtml(format(startCoords))}</span><span><b>终点</b>${escapeHtml(format(endCoords))}</span>`;
}

function updateNavStopSummary() {
  const endpointLabels = [
    startKey ? `起点：${nodeLabel(startKey)}` : '',
    endKey ? `终点：${nodeLabel(endKey)}` : ''
  ].filter(Boolean);
  updateAltEndpoints();
  if (!endpointLabels.length) {
    setText('navStopSummary', '点击地图设置起点，再次点击设置终点。端点会自动吸附到最近道路节点。');
    return;
  }
  setText('navStopSummary', endpointLabels.join('；'));
}

function iconFor(kind, label) {
  return L.divIcon({ className: `node-marker ${kind}`, html: `<span>${label}</span>`, iconSize: [27, 27], iconAnchor: [13.5, 13.5] });
}


function syncDriveStatusbar() {
  const bar = $('driveStatusbar');
  const stage = document.querySelector('.map-stage');
  if (!bar) return;
  const visible = activeRoute.length > 1;
  bar.hidden = !visible;
  stage?.classList.toggle('has-drive-status', visible);
  if (!visible) return;
  const pause = $('drivePauseBtn');
  if (pause) pause.hidden = !driveState;
  const speed = $('driveSpeed');
  if (speed) {
    const speedLabel = speed.closest('.drive-status-speed');
    if (speedLabel) speedLabel.hidden = !driveState;
  }
  setText('driveStatusStrategy', $('strategyLabel')?.textContent || '当前路线');
  if (!driveState) {
    const distance = routeDistance(activeRoute);
    setText('driveRemaining', `剩余 ${(distance / 1000).toFixed(2)} km`);
  }
}

function draw() {
  routeMotionToken += 1;
  layers.route.clearLayers();
  layers.routeMotion.clearLayers();
  layers.endpoints.clearLayers();
  layers.driveBubble.clearLayers();
  syncNetworkDisplay();
  if (activeRoute.length > 1 && activeRouteEdges.length) {
    L.polyline(latLngs(activeRoute), { color: '#7d302d', weight: 13, opacity: .72, lineCap: 'round', lineJoin: 'round' }).addTo(layers.route);
    L.polyline(latLngs(activeRoute), { color: '#e45f4d', weight: 8, opacity: .98, lineCap: 'round', lineJoin: 'round' }).addTo(layers.route);
    L.polyline(latLngs(activeRoute), { color: '#ffd0a5', weight: 3, opacity: .95, dashArray: '12 10', lineCap: 'round', lineJoin: 'round' }).addTo(layers.route);
    startRouteConveyor(activeRoute);
  }
  if (startKey && point(startKey)) {
    L.marker(point(startKey), { icon: iconFor('start', '起'), draggable: true, title: '拖动起点' }).on('dragend', (event) => moveEndpoint('start', event.target.getLatLng())).addTo(layers.endpoints);
  }
  if (endKey && point(endKey)) {
    L.marker(point(endKey), { icon: iconFor('end', '终'), draggable: true, title: '拖动终点' }).on('dragend', (event) => moveEndpoint('end', event.target.getLatLng())).addTo(layers.endpoints);
  }
  if (activeRoute.length > 1 && startKey && point(startKey)) {
    const bubble = L.marker(point(startKey), {
      icon: L.divIcon({
        className: 'drive-bubble-anchor',
        html: '<button type="button" class="drive-bubble-button">▶ 模拟行驶</button>',
        iconSize: [126, 38],
        iconAnchor: [63, 52]
      }),
      interactive: true,
      zIndexOffset: 1200,
      title: '从起点模拟车辆行驶'
    });
    bubble.on('click', (event) => {
      if (event.originalEvent) L.DomEvent.stopPropagation(event.originalEvent);
      drive();
    });
    bubble.addTo(layers.driveBubble);
  }
  syncDriveStatusbar();
}

function startRouteConveyor(ids) {
  routeMotionToken += 1;
  const token = routeMotionToken;
  if (ids.length < 2) return;
  const segmentLengths = routeSegmentDistances(ids);
  const total = segmentLengths.reduce((sum, value) => sum + value, 0);
  const dotCount = Math.min(12, Math.max(6, Math.ceil(total / 140)));
  const dots = Array.from({ length: dotCount }, () => L.circleMarker(point(ids[0]), { radius: 4, color: '#fff8df', weight: 1.5, fillColor: '#fff0a8', fillOpacity: .98, className: 'route-motion-dot', interactive: false }).addTo(layers.routeMotion));
  const locate = (progress) => {
    let distance = ((progress % 1) + 1) % 1 * total;
    for (let index = 0; index < segmentLengths.length; index += 1) {
      if (distance <= segmentLengths[index]) {
        const ratio = segmentLengths[index] ? distance / segmentLengths[index] : 0;
        const a = point(ids[index]);
        const b = point(ids[index + 1]);
        return [a[0] + (b[0] - a[0]) * ratio, a[1] + (b[1] - a[1]) * ratio];
      }
      distance -= segmentLengths[index];
    }
    return point(ids.at(-1));
  };
  const startedAt = performance.now();
  const animate = (now) => {
    if (token !== routeMotionToken) return;
    const phase = (now - startedAt) / 4200;
    dots.forEach((dot, index) => dot.setLatLng(locate(phase + index / dotCount)));
    window.requestAnimationFrame(animate);
  };
  window.requestAnimationFrame(animate);
}

async function runMapSearch() {
  const input = $('mapSearchInput');
  const query = input.value.trim();
  if (!query) return;
  $('regionQuery').value = query;
  await loadRegion();
}

function setBasemap(style) {
  if (style === activeBasemap) return;
  if (!basemapLayers[style]) {
    setStatus('底图样式不可用，请重新选择', 'ready');
    return;
  }
  map.removeLayer(basemapLayers[activeBasemap]);
  activeBasemap = style;
  resetBasemapLoadState(activeBasemap);
  basemapLayers[activeBasemap].addTo(map);
  const label = style === 'baidu' ? '百度地图' : style === 'hot' ? 'OSM 人文样式' : 'OSM 标准样式';
  setText('mapAreaLabel', `真实区域底图 / ${label}`);
  setStatus(style === 'baidu' ? '已切换百度底图 · 百度图层与 OSM 路网可能存在坐标偏移' : `已切换真实区域底图 · ${label}`, 'ready');
}

async function loadRegion() {
  const query = $('regionQuery').value.trim();
  if (!query || busy) return;
  const button = $('regionBtn');
  button.disabled = true;
  setStatus(`正在加载真实区域底图 · ${query}…`, 'live');
  const controller = new AbortController();
  const timeout = window.setTimeout(() => controller.abort(), 8000);
  try {
    const response = await fetch(`https://nominatim.openstreetmap.org/search?format=jsonv2&limit=1&accept-language=zh-CN&q=${encodeURIComponent(query)}`, { headers: { Accept: 'application/json' }, signal: controller.signal });
    if (!response.ok) throw new Error('区域服务暂不可用');
    const [result] = await response.json();
    if (!result) throw new Error('没有找到匹配区域');
    const bounds = [[Number(result.boundingbox[0]), Number(result.boundingbox[2])], [Number(result.boundingbox[1]), Number(result.boundingbox[3])]];
    map.fitBounds(bounds, { padding: [55, 55], maxZoom: 15, animate: true });
    window.setTimeout(refreshMapSize, 250);
    setText('mapAreaLabel', `真实区域底图 / ${result.display_name.split(',')[0]}`);
    setStatus(`已加载真实区域底图 · ${result.display_name.split(',')[0]}`, 'ready');
  } catch (error) {
    setStatus(`区域加载失败 · ${error.name === 'AbortError' ? '请求超时，请稍后重试' : error.message}`);
  } finally {
    window.clearTimeout(timeout);
    button.disabled = false;
  }
}

function setEndpointFromLatLng(kind, latlng) {
  const coords = [latlng.lat, latlng.lng];
  const key = `pending:${kind}`;
  backendNodes[key] = coords;
  if (kind === 'start') { startKey = key; startCoords = coords; } else { endKey = key; endCoords = coords; }
  setFieldValue(kind === 'start' ? 'startNode' : 'endNode', `${coords[0].toFixed(5)}, ${coords[1].toFixed(5)} · 待路网吸附`);
  updateNavStopSummary();
  return key;
}

function parseCoordinateValue(value) {
  const parts = String(value || '').trim().split(/[,，\s]+/).filter(Boolean);
  if (parts.length !== 2) throw new Error('坐标格式应为“纬度,经度”');
  let first = Number(parts[0]);
  let second = Number(parts[1]);
  if (!Number.isFinite(first) || !Number.isFinite(second)) throw new Error('坐标必须是数字');
  // Allow both lat,lon and lon,lat; a longitude outside [-90, 90] is the cue.
  if (Math.abs(first) > 90 && Math.abs(second) <= 90) {
    [first, second] = [second, first];
  }
  const lat = first;
  const lon = second;
  if (lat < -90 || lat > 90) throw new Error('纬度应在 -90 到 90 之间');
  if (lon < -180 || lon > 180) throw new Error('经度应在 -180 到 180 之间');
  return [lat, lon];
}

function applyCoordinateEndpoints() {
  try {
    const start = parseCoordinateValue($('startCoordinate')?.value);
    const end = parseCoordinateValue($('endCoordinate')?.value);
    setEndpointFromLatLng('start', L.latLng(start[0], start[1]));
    setEndpointFromLatLng('end', L.latLng(end[0], end[1]));
    clearMultiRouteResult();
    activeRoute = [];
    activeRouteEdges = [];
    activeRouteEnergy = null;
    cancelAnimations();
    draw();
    updateMetrics(false);
    syncTrafficControls();
    map.fitBounds(L.latLngBounds([start, end]), { padding: [70, 70], maxZoom: 15, animate: true });
    setText('resultBadge', '待规划');
    setText('routeHint', '坐标已设置，点击“开始规划”');
    setStatus('已通过坐标设置起终点，可开始规划', 'ready');
  } catch (error) {
    markRouteFailure(`坐标输入错误 · ${error.message}`);
    setStatus(`坐标输入错误 · ${error.message}`, 'error');
  }
}

async function moveEndpoint(kind, latlng) {
  if (!setEndpointFromLatLng(kind, latlng)) return;
  clearMultiRouteResult();
  activeRoute = [];
  activeRouteEdges = [];
  activeRouteEnergy = null;
  cancelAnimations(); draw(); updateMetrics(false); syncTrafficControls(); setStatus('已更新端点，可重新规划');
}

async function requestBackendRoute() {
  if (!startCoords || !endCoords) throw new Error('请先在地图上点击起点和终点');
  const trafficActive = Boolean(trafficScenarioState && trafficScenarioState.level !== 'off');
  const customTrafficActive = customTrafficEvents.length > 0;
  const routeMode = $('routeMode').value;
  const energyMode = routeMode === '省能耗';
  if ((trafficActive || customTrafficActive || energyMode) && !window.G4MultiRouteApi) {
    throw new Error('多路径规划接口未加载，请刷新页面');
  }
  if ((trafficActive || customTrafficActive || energyMode) && window.G4MultiRouteApi) {
    const preference = readPreferenceOptions();
    const vehicle = readVehicleOptions();
    const payload = await window.G4MultiRouteApi.plan({
      dataset: ACTIVE_NETWORK_DATASET,
      algorithm: $('algorithm').value === 'CH' ? 'A*' : $('algorithm').value,
      route_count: 1,
      candidate_strategy: 'objectives',
      include_snapshots: Boolean($('searchAnimation')?.checked),
      start: { lat: startCoords[0], lon: startCoords[1] },
      end: { lat: endCoords[0], lon: endCoords[1] },
      traffic_events: customTrafficEventPayload(),
      options: {
        route_mode: routeMode,
        avoid_highway: Boolean($('avoidHighway')?.checked),
        avoid_traffic: Boolean($('avoidTraffic')?.checked),
        ...preference,
        prefer_scenic: preference.prefer_scenic || routeMode === '风景',
        vehicle,
        ...trafficRequestOptions()
      }
    });
    const candidate = payload.candidates?.[0];
    if (!candidate || !Array.isArray(candidate.path) || candidate.path.length < 2) {
      throw new Error('当前拥堵条件下没有返回可行路线');
    }
    lastTrafficDiagnostics = payload.multi_route || null;
    activeRouteEnergy = energyFromCandidate(candidate);
    renderEnergySummary(activeRouteEnergy);
    Object.entries(payload.nodes || {}).forEach(([key, coords]) => { backendNodes[key] = [Number(coords.lat), Number(coords.lon)]; });
    startKey = payload.start?.id || startKey;
    endKey = payload.end?.id || endKey;
    startCoords = startKey ? point(startKey) : startCoords;
    endCoords = endKey ? point(endKey) : endCoords;
    setFieldValue('startNode', `${formatNodeId(startKey)} · 已吸附道路节点`);
    setFieldValue('endNode', `${formatNodeId(endKey)} · 已吸附道路节点`);
    updateNavStopSummary();
    return {
      path: candidate.path,
      edges: candidate.edges || [],
      snapshots: candidate.snapshots || payload.snapshots || [],
      expanded: candidate.expanded ?? payload.expanded ?? 0,
      queuePushes: candidate.queue_pushes ?? payload.queue_pushes ?? 0,
      server_ms: payload.server_ms,
      nodes: payload.nodes,
      start: payload.start,
      end: payload.end
    };
  }
  const response = await fetch(SERVER_ROUTE_URL, {
    method: 'POST',
    headers: { Accept: 'application/json', 'Content-Type': 'application/json' },
    body: JSON.stringify({
      dataset: ACTIVE_NETWORK_DATASET,
      algorithm: $('algorithm').value,
      start: { lat: startCoords[0], lon: startCoords[1] },
      end: { lat: endCoords[0], lon: endCoords[1] },
      include_snapshots: Boolean($('searchAnimation')?.checked),
      options: {
        route_mode: routeMode,
        avoid_highway: Boolean($('avoidHighway')?.checked),
        avoid_traffic: Boolean($('avoidTraffic')?.checked),
        avoid_toll: Boolean($('avoidToll')?.checked),
        use_observed_speed: Boolean($('useObservedSpeed')?.checked),
        prefer_charging: Boolean($('preferCharging')?.checked) || Boolean($('requireCharging')?.checked),
        prefer_scenic: Boolean($('preferScenic')?.checked) || routeMode === '风景'
      }
    })
  });
  const payload = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(payload.error || `服务器 HTTP ${response.status}`);
  activeRouteEnergy = energyFromPayload(payload);
  renderEnergySummary(activeRouteEnergy);
  Object.entries(payload.nodes || {}).forEach(([key, coords]) => { backendNodes[key] = [Number(coords.lat), Number(coords.lon)]; });
  startKey = payload.start.id;
  endKey = payload.end.id;
  startCoords = point(startKey);
  endCoords = point(endKey);
  setFieldValue('startNode', `${formatNodeId(startKey)} · 已吸附道路节点`);
  setFieldValue('endNode', `${formatNodeId(endKey)} · 已吸附道路节点`);
  updateNavStopSummary();
  return payload;
}

function a2RouteMode() {
  const selected = $('routeMode')?.value || '最快';
  return selected === '省油' ? '省能耗' : selected;
}

function readNumberField(id, label) {
  const value = Number($(id)?.value);
  if (!Number.isFinite(value)) throw new Error(`${label}必须是数字`);
  return value;
}

function readVehicleOptions() {
  const vehicle = {
    mass_kg: readNumberField('vehicleMass', '车辆质量'),
    rolling_resistance: readNumberField('vehicleRollingResistance', '滚阻系数'),
    drag_area_m2: readNumberField('vehicleDragArea', '风阻面积'),
    drivetrain_efficiency: readNumberField('vehicleDrivetrain', '传动效率'),
    regen_efficiency: readNumberField('vehicleRegen', '回收效率'),
    auxiliary_power_w: readNumberField('vehicleAuxPower', '辅助功率'),
    battery_capacity_kwh: readNumberField('vehicleBattery', '电池容量')
  };
  const ranges = {
    mass_kg: [500, 5000, '车辆质量'],
    rolling_resistance: [0.005, 0.03, '滚阻系数'],
    drag_area_m2: [0.2, 2, '风阻面积'],
    drivetrain_efficiency: [0.5, 1, '传动效率'],
    regen_efficiency: [0, 0.9, '回收效率'],
    auxiliary_power_w: [0, 3000, '辅助功率'],
    battery_capacity_kwh: [10, 200, '电池容量']
  };
  Object.entries(ranges).forEach(([key, [min, max, label]]) => {
    if (vehicle[key] < min || vehicle[key] > max) throw new Error(`${label}应在 ${min} 到 ${max} 之间`);
  });
  return vehicle;
}

function readOptionalNumber(id) {
  const raw = $(id)?.value?.trim();
  if (!raw) return null;
  const value = Number(raw);
  return Number.isFinite(value) ? value : null;
}

function readPreferenceOptions() {
  const requireCharging = Boolean($('requireCharging')?.checked);
  const preferCharging = Boolean($('preferCharging')?.checked) || requireCharging;
  const vehicleRange = readOptionalNumber('vehicleRange');
  if (requireCharging && vehicleRange == null) throw new Error('“必须充电”需要填写续航 km');
  if (vehicleRange != null && (vehicleRange < 50 || vehicleRange > 1000)) throw new Error('续航应在 50 到 1000 km 之间');
  const reserve = readOptionalNumber('reserveRange') ?? 0;
  if (reserve < 0 || reserve > 500) throw new Error('预留续航应在 0 到 500 km 之间');
  return {
    avoid_toll: Boolean($('avoidToll')?.checked),
    hard_avoid_traffic: Boolean($('hardAvoidTraffic')?.checked),
    prefer_charging: preferCharging,
    prefer_scenic: Boolean($('preferScenic')?.checked),
    require_charging: requireCharging,
    vehicle_range_km: vehicleRange,
    reserve_range_km: reserve,
    use_observed_speed: Boolean($('useObservedSpeed')?.checked)
  };
}

function trafficLevel() {
  return $('trafficLevel')?.value || 'off';
}

function trafficTimeStep() {
  const value = Number($('trafficTimeStep')?.value ?? 0);
  if (!Number.isInteger(value) || value < 0 || value > 1000) throw new Error('场景步长应为 0 到 1000 的整数');
  return value;
}

function trafficSeed() {
  const value = Number($('trafficSeed')?.value ?? 20261201);
  if (!Number.isInteger(value) || value < 0 || value > 2147483647) throw new Error('随机种子应为 0 到 2147483647 的整数');
  return value;
}

function trafficRequestOptions() {
  const state = trafficScenarioState;
  if (!state || state.level === 'off') return { traffic_level: 'off', traffic_seed: trafficSeed(), time_step: 0 };
  return {
    traffic_level: state.level,
    traffic_seed: state.seed,
    time_step: state.time_step,
    closed_edge_ids: [...closedTrafficEdges]
  };
}

function customTrafficEventPayload() {
  return customTrafficEvents.map((event) => {
    const payload = { edge_id: Number(event.edge_id) };
    if (Number.isFinite(event.travel_time_factor)) payload.travel_time_factor = event.travel_time_factor;
    if (Number.isFinite(event.speed_kmh) && event.speed_kmh > 0) payload.speed_kmh = event.speed_kmh;
    if (event.closed) payload.closed = true;
    if (event.day_type) payload.day_type = event.day_type;
    if (event.time_slot) payload.time_slot = event.time_slot;
    return payload;
  }).filter((event) => Number.isInteger(event.edge_id) && event.edge_id > 0);
}

function trafficEventDefaults(type) {
  return {
    congestion: { factor: 2.0, speed: null, closed: false },
    severe: { factor: 3.5, speed: null, closed: false },
    accident: { factor: 3.0, speed: 15, closed: false },
    construction: { factor: 2.0, speed: 25, closed: false },
    closure: { factor: 1.0, speed: null, closed: true }
  }[type] || { factor: 2.0, speed: null, closed: false };
}

function customEventTypeLabel(type) {
  return ({ congestion: '拥堵', severe: '严重拥堵', accident: '事故', construction: '施工', closure: '封路' })[type] || '拥堵';
}

function populateCustomEventEdges() {
  const select = $('customEventEdge');
  if (!select) return;
  const current = select.value;
  const rows = [];
  const seen = new Set();
  (activeRouteEdges || []).forEach((edge) => {
    const id = Number(edge.edge_order ?? edge.edge_id);
    if (!Number.isInteger(id) || id <= 0 || seen.has(id)) return;
    seen.add(id);
    const name = edge.name || edge.highway || '道路';
    rows.push(`<option value="${id}">${escapeHtml(`${name} · #${id}`)}</option>`);
  });
  select.innerHTML = `<option value="">手动填写边 ID</option>${rows.join('')}`;
  if ([...select.options].some((option) => option.value === current)) select.value = current;
}

function customEventColor(event) {
  if (event.closed) return '#492f38';
  const factor = Number(event.travel_time_factor || 1);
  if (factor >= 3) return '#d94f45';
  if (factor >= 2) return '#e08b38';
  return '#dfc04f';
}

function renderCustomTrafficEvents() {
  const list = $('customEventList');
  if (!list) return;
  const clear = $('clearCustomEventsBtn');
  if (clear) clear.disabled = customTrafficEvents.length === 0;
  if (!customTrafficEvents.length) {
    list.innerHTML = '<p class="custom-event-empty">还没有自定义事件；可点当前路线路段或手动输入 edge ID 添加。</p>';
  } else {
    list.innerHTML = customTrafficEvents.map((event, index) => {
      const details = [
        event.closed ? '封路' : `${Number(event.travel_time_factor).toFixed(1)}×`,
        Number.isFinite(event.speed_kmh) && event.speed_kmh > 0 ? `${event.speed_kmh} km/h` : '',
        event.day_type ? ({ weekday: '工作日', weekend: '周末' }[event.day_type] || event.day_type) : '',
        event.time_slot ? ({ morning: '早高峰', noon: '午间', evening: '晚高峰', evening_late: '夜间' }[event.time_slot] || event.time_slot) : ''
      ].filter(Boolean).join(' · ');
      return `<div class="custom-event-item" style="--event-color:${customEventColor(event)}"><span class="custom-event-swatch"></span><div><strong>#${event.edge_id} · ${escapeHtml(customEventTypeLabel(event.type))}</strong><small>${details ? `· ${escapeHtml(details)}` : ''}</small></div><button type="button" class="custom-event-remove" data-custom-event-index="${index}" aria-label="删除事件">×</button></div>`;
    }).join('');
  }
  layers.customTraffic.clearLayers();
  layers.customTraffic.addTo(map);
  customTrafficEvents.forEach((event) => {
    const edge = (activeRouteEdges || []).find((item) => Number(item.edge_order ?? item.edge_id) === Number(event.edge_id));
    const points = (Array.isArray(edge?.geometry) ? edge.geometry : []).map(multiRouteLatLng).filter(Boolean);
    if (points.length < 2) return;
    L.polyline(points, { color: customEventColor(event), weight: 5, opacity: .9, dashArray: event.closed ? '7 5' : null }).addTo(layers.customTraffic);
  });
  renderTrafficSummary();
}

function renderTrafficSummary() {
  const element = $('trafficSummary');
  if (!element) return;
  if (!trafficScenarioState || trafficScenarioState.level === 'off') {
    element.textContent = customTrafficEvents.length
      ? `交通场景未加载 · 自定义事件 ${customTrafficEvents.length} 条`
      : '交通场景未加载';
    return;
  }
  const scenario = trafficScenarioState.scenario || {};
  const p50 = Number(scenario.factor_p50);
  const p90 = Number(scenario.factor_p90);
  const parts = [
    `${trafficScenarioState.level === 'light' ? '轻度' : trafficScenarioState.level === 'moderate' ? '中度' : '重度'}`,
    `${Number(scenario.event_count || 0)} 条拥堵边`,
    Number.isFinite(p50) ? `P50 ${p50.toFixed(2)}×` : '',
    Number.isFinite(p90) ? `P90 ${p90.toFixed(2)}×` : '',
    `封路 ${closedTrafficEdges.size} 条`,
    `自定义事件 ${customTrafficEvents.length} 条`
  ].filter(Boolean);
  if (lastTrafficDiagnostics) {
    const active = Number(lastTrafficDiagnostics.active_traffic_events);
    if (Number.isFinite(active)) parts.push(`规划活跃事件 ${active} 条`);
    if (lastTrafficDiagnostics.traffic_data_source) parts.push(`来源 ${lastTrafficDiagnostics.traffic_data_source}`);
    const unknown = Number(lastTrafficDiagnostics.unknown_traffic_edge_ids?.length);
    if (unknown > 0) parts.push(`未知边 ${unknown} 条`);
  }
  element.textContent = parts.join(' · ');
}

function readCustomEventNumber(id, label, { min = -Infinity, max = Infinity, optional = false } = {}) {
  const raw = $(id)?.value;
  if (optional && (raw === '' || raw == null)) return null;
  const value = Number(raw);
  if (!Number.isFinite(value) || value < min || value > max) throw new Error(`${label}应在 ${min} 到 ${max} 之间`);
  return value;
}

function addCustomTrafficEvent() {
  try {
    const selectedEdge = Number($('customEventEdge')?.value);
    const manualEdge = Number($('customEventEdgeId')?.value);
    const edgeId = Number.isInteger(selectedEdge) && selectedEdge > 0 ? selectedEdge : manualEdge;
    if (!Number.isInteger(edgeId) || edgeId <= 0) throw new Error('请选择当前路线路段或填写有效边 ID');
    const type = $('customEventType')?.value || 'congestion';
    const closed = Boolean($('customEventClosed')?.checked) || type === 'closure';
    const factor = closed ? 1 : readCustomEventNumber('customEventFactor', '时间倍率', { min: 1, max: 10 });
    const speed = readCustomEventNumber('customEventSpeed', '覆盖速度', { min: 0, max: 130, optional: true });
    const dayType = $('customEventDayType')?.value || '';
    const timeSlot = $('customEventSlot')?.value || '';
    customTrafficEvents.push({ edge_id: edgeId, type, closed, travel_time_factor: factor, speed_kmh: speed, day_type: dayType, time_slot: timeSlot });
    lastTrafficDiagnostics = null;
    renderCustomTrafficEvents();
    setStatus(`已添加交通事件 · #${edgeId} ${customEventTypeLabel(type)}`, 'ready');
  } catch (error) {
    setStatus(`交通事件参数错误 · ${error.message}`, 'ready');
  }
}

function clearCustomTrafficEvents() {
  customTrafficEvents = [];
  lastTrafficDiagnostics = null;
  renderCustomTrafficEvents();
  setStatus('已清空自定义交通事件', 'ready');
}

function energyFromCandidate(candidate) {
  if (!candidate) return null;
  const total = Number(candidate.estimated_energy_kwh);
  if (!Number.isFinite(total)) return null;
  return {
    total,
    flat: Number(candidate.estimated_energy_flat_kwh),
    terrain: Number(candidate.terrain_energy_delta_kwh),
    per100: Number(candidate.energy_per_100km),
    battery: Number(candidate.battery_percent_used),
    range: Number(candidate.estimated_range_km),
    model: candidate.energy_model || '',
    time: Number(candidate.estimated_time_s)
  };
}

function energyFromPayload(payload) {
  if (!payload) return null;
  return energyFromCandidate(payload);
}

function renderEnergySummary(energy) {
  const section = $('energySummary');
  if (!section) return;
  if (!energy || !Number.isFinite(Number(energy.total))) {
    section.hidden = true;
    if (!$('routeDock')?.hidden && !dockHeightManual) applyDefaultDockHeight();
    return;
  }
  section.hidden = false;
  if (!$('routeDock')?.hidden && !dockHeightManual) applyDefaultDockHeight();
  const format = (value, digits = 2) => (Number.isFinite(Number(value)) ? Number(value).toFixed(digits) : '—');
  setText('energyTotal', format(energy.total));
  setText('energyPer100', format(energy.per100));
  setText('energyTerrain', format(energy.terrain, 3));
  setText('energyFlat', format(energy.flat, 3));
  setText('energyBattery', format(energy.battery, 1));
  setText('energyRange', format(energy.range, 0));
  setText('energyModelLabel', energy.model || '能耗模型');
  const hint = Number.isFinite(energy.time) ? `预计用时 ${Math.round(energy.time / 60)} min` : '';
  setText('energyHint', hint);
}

function clearTrafficLayer() {
  layers.traffic.clearLayers();
  trafficScenarioState = null;
  activeTrafficRunId = null;
  closedTrafficEdges.clear();
  lastTrafficDiagnostics = null;
  const legend = $('trafficMapLegend');
  if (legend) legend.hidden = true;
  syncTrafficButton();
  setText('trafficExperimentStatus', '交通图层未加载');
  renderTrafficSummary();
  syncTrafficControls();
}

function trafficEdgeStyle(edge) {
  if (edge.closed) return { color: '#492f38', weight: 5, opacity: .92, dashArray: '7 5' };
  const factor = Number(edge.travel_time_factor || 1);
  if (factor >= 2) return { color: '#d94f45', weight: 4.5, opacity: .84 };
  if (factor >= 1.5) return { color: '#e08b38', weight: 4, opacity: .8 };
  return { color: '#dfc04f', weight: 3.5, opacity: .76 };
}

function renderTrafficLayer(payload) {
  layers.traffic.clearLayers();
  const edges = Array.isArray(payload?.edges) ? payload.edges : [];
  edges.forEach((edge) => {
    const edgeId = Number(edge.edge_id);
    const closed = Boolean(edge.closed) || closedTrafficEdges.has(edgeId);
    const coordinates = (Array.isArray(edge.geometry) ? edge.geometry : [])
      .map((position) => [Number(position.lat), Number(position.lon)])
      .filter(([lat, lon]) => Number.isFinite(lat) && Number.isFinite(lon));
    if (coordinates.length < 2) return;
    const line = L.polyline(coordinates, {
      ...trafficEdgeStyle({ ...edge, closed }),
      lineCap: 'round',
      lineJoin: 'round',
      className: 'traffic-scenario-line',
      interactive: true,
      bubblingMouseEvents: false
    });
    line.on('click', () => toggleClosedEdge(edgeId));
    line.addTo(layers.traffic);
  });
  if (edges.length) layers.traffic.addTo(map);
  const legend = $('trafficMapLegend');
  if (legend) legend.hidden = edges.length === 0;
}

function toggleClosedEdge(edgeId) {
  if (!Number.isInteger(edgeId) || !trafficScenarioState) return;
  if (closedTrafficEdges.has(edgeId)) closedTrafficEdges.delete(edgeId);
  else closedTrafficEdges.add(edgeId);
  lastTrafficDiagnostics = null;
  renderTrafficLayer(trafficScenarioState);
  setText('trafficExperimentStatus', `已封路 ${closedTrafficEdges.size} 条 · 点“路线”按封路重算`);
  setStatus(`已标记封路 ${closedTrafficEdges.size} 条`, 'ready');
  renderTrafficSummary();
  syncTrafficControls();
}

function syncTrafficControls() {
  const hasScenario = Boolean(trafficScenarioState && trafficScenarioState.level !== 'off');
  const hasRoute = activeRouteEdges.length > 0;
  const driving = Boolean(driveState);
  const blocked = busy && !driving;
  const clearTraffic = $('clearTrafficBtn');
  if (clearTraffic) clearTraffic.disabled = blocked || !hasScenario;
  const offRoute = $('offRouteBtn');
  if (offRoute) offRoute.disabled = blocked || !hasRoute;
  const battery = $('batteryRerouteBtn');
  if (battery) battery.disabled = blocked || !hasRoute;
  const trafficReroute = $('trafficRerouteBtn');
  if (trafficReroute) trafficReroute.disabled = blocked || !hasRoute || !hasScenario;
  const closedReroute = $('closedRerouteBtn');
  if (closedReroute) closedReroute.disabled = blocked || !hasRoute || closedTrafficEdges.size === 0;
  const manualReroute = $('manualRerouteBtn');
  if (manualReroute) manualReroute.disabled = blocked || !hasRoute;
  const clearClosure = $('clearClosureBtn');
  if (clearClosure) clearClosure.disabled = closedTrafficEdges.size === 0;
}

async function loadTrafficScenario() {
  if (busy) return;
  const level = trafficLevel();
  let timeStep;
  let seed;
  try {
    timeStep = trafficTimeStep();
    seed = trafficSeed();
  } catch (error) {
    setText('trafficExperimentStatus', error.message);
    setStatus(`交通场景参数错误 · ${error.message}`, 'ready');
    return;
  }
  if (trafficAbortController) trafficAbortController.abort();
  const runId = `traffic-${Date.now()}-${String(++trafficRunSequence).padStart(3, '0')}`;
  activeTrafficRunId = runId;
  trafficAbortController = new AbortController();
  const button = $('trafficScenarioBtn');
  if (button) button.disabled = true;
  if (level === 'off') {
    clearTrafficLayer();
    if (button) button.disabled = false;
    setStatus('已关闭实时交通实验图层', 'ready');
    return;
  }
  setText('trafficExperimentStatus', `${runId} · 正在加载${level === 'light' ? '轻度' : level === 'moderate' ? '中度' : '重度'}拥堵图层`);
  setStatus(`交通场景加载中 · ${runId}`, 'live');
  const params = new URLSearchParams({ dataset: ACTIVE_NETWORK_DATASET, level, seed: String(seed), time_step: String(timeStep) });
  if (closedTrafficEdges.size) params.set('closed_edges', [...closedTrafficEdges].join(','));
  try {
    const response = await fetch(`/api/v1/traffic/scenario?${params.toString()}`, {
      headers: { Accept: 'application/json' },
      signal: trafficAbortController.signal,
      cache: 'no-store'
    });
    const payload = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(payload.error || `交通场景 HTTP ${response.status}`);
    if (activeTrafficRunId !== runId) return;
    trafficScenarioState = { ...payload, runId, level, seed, time_step: timeStep };
    renderTrafficLayer(payload);
    renderTrafficSummary();
    if (Array.isArray(payload.bounds) && payload.bounds.length === 4 && !driveState) {
      const [minLat, minLon, maxLat, maxLon] = payload.bounds.map(Number);
      if ([minLat, minLon, maxLat, maxLon].every(Number.isFinite)) {
        map.fitBounds([[minLat, minLon], [maxLat, maxLon]], { padding: [70, 70], maxZoom: 12, animate: true });
      }
    }
    const summary = payload.scenario || {};
    setText('trafficExperimentStatus', `${runId} · ${summary.event_count || 0} 条拥堵边 · 橙色=拥堵但可通行，黑色虚线=封路；自定义事件 ${customTrafficEvents.length} 条`);
    setStatus(`交通图层加载完成 · ${runId} · 拥堵仍可通行`, 'ready');
    syncTrafficButton();
    syncTrafficControls();
  } catch (error) {
    if (error?.name === 'AbortError' || activeTrafficRunId !== runId) return;
    clearTrafficLayer();
    setText('trafficExperimentStatus', `${runId} · 加载失败 · ${error.message}`);
    setStatus(`交通图层加载失败 · ${runId}`, 'ready');
  } finally {
    if (activeTrafficRunId === runId) {
      trafficAbortController = null;
      if (button) button.disabled = false;
      syncTrafficControls();
    }
  }
}

function renderRerouteResult(runId, payload) {
  const section = $('rerouteSection');
  const summary = $('rerouteSummary');
  if (!section || !summary) return;
  const info = payload?.reroute || {};
  section.hidden = false;
  setText('rerouteStatus', info.path_changed ? '已切换' : '保持原路');
  const changedDistance = Number(info.changed_distance_m);
  const extraTime = Number(info.extra_time_s);
  const rejoinDistance = Number(info.rejoin_distance_m);
  const switchLabels = {
    faster_route: '更快路线',
    shorter_route: '更短路线',
    avoid_traffic: '避开拥堵',
    avoid_closure: '避开封路',
    rejoin: '汇合原路线',
    keep_route: '保持原路线',
    unchanged: '保持原路线',
    no_previous_route: '无旧路线可比较'
  };
  const triggerLabels = {
    traffic: '拥堵',
    closed: '封路',
    off_route: '偏航',
    battery: '低电量',
    manual: '手动'
  };
  summary.innerHTML = `
    <div class="reroute-result-row"><span>本次运行</span><strong>${escapeHtml(runId)}</strong></div>
    <div class="reroute-result-row"><span>触发原因</span><strong>${escapeHtml(triggerLabels[info.trigger] || info.trigger || '—')}${info.trigger_applied === false ? ' · 未生效' : ''}</strong></div>
    <div class="reroute-result-row"><span>路线变化</span><strong>${info.path_changed ? '已切换至新路线' : '未变化'}</strong></div>
    <div class="reroute-result-row"><span>变化里程</span><strong>${Number.isFinite(changedDistance) ? `${(changedDistance / 1000).toFixed(2)} km` : '—'}</strong></div>
    <div class="reroute-result-row"><span>时间变化</span><strong>${Number.isFinite(extraTime) ? `${extraTime >= 0 ? '+' : ''}${extraTime.toFixed(1)} s` : '—'}</strong></div>
    <div class="reroute-result-row"><span>汇合距离</span><strong>${Number.isFinite(rejoinDistance) ? `${(rejoinDistance / 1000).toFixed(2)} km` : '—'}</strong></div>
    <div class="reroute-result-row"><span>旧路线状态</span><strong>${info.old_route_blocked == null ? '—' : (info.old_route_blocked ? '旧路线被封' : '旧路线可用')}</strong></div>
    <div class="reroute-result-row"><span>切换原因</span><strong>${escapeHtml(switchLabels[info.switch_reason] || info.switch_reason || '—')}</strong></div>`;
}

async function rerouteWithTraffic(trigger = 'traffic') {
  const driving = Boolean(driveState && vehicleLastPosition);
  if ((busy && !driving) || !startCoords || !endCoords || !activeRouteEdges.length) return;
  if (!trafficScenarioState && trigger === 'traffic') return;
  if (trigger === 'closed' && closedTrafficEdges.size === 0) {
    setStatus('请先点击拥堵边封路，再执行封路重规划', 'ready');
    return;
  }
  let vehicle;
  let preference;
  try {
    vehicle = readVehicleOptions();
    preference = readPreferenceOptions();
  } catch (error) {
    setStatus(`参数错误 · ${error.message}`, 'ready');
    return;
  }
  if (trigger === 'battery' && readOptionalNumber('vehicleRange') == null) {
    setStatus('低电量重规划需要先在“拓展功能”填写续航 km', 'ready');
    return;
  }

  let start = driving ? vehicleLastPosition : startCoords;
  if (trigger === 'off_route') {
    const middleId = activeRoute[Math.floor(activeRoute.length / 2)];
    const base = driving ? vehicleLastPosition : (middleId ? point(middleId) : startCoords);
    start = [base[0] + 0.0025, base[1] + 0.0025];
  }
  const fromIndex = driving ? Math.max(0, vehicleLastEdgeIndex) : 0;
  const previousEdgeIds = activeRouteEdges.slice(fromIndex)
    .map((edge) => Number(edge.edge_order ?? edge.edge_id))
    .filter(Number.isInteger);
  const previousEdgeId = fromIndex > 0
    ? Number(activeRouteEdges[fromIndex - 1]?.edge_order ?? activeRouteEdges[fromIndex - 1]?.edge_id)
    : null;

  if (driving && driveState) {
    driveState.paused = true;
    driveState.lastAt = performance.now();
    const pause = $('drivePauseBtn');
    if (pause) pause.textContent = '继续';
    setText('resultBadge', '重规划中');
  }

  const runId = `reroute-${Date.now()}-${String(++rerouteRunSequence).padStart(3, '0')}`;
  activeRerouteRunId = runId;
  busy = true;
  setButtons(true);
  setText('trafficExperimentStatus', `${runId} · 正在根据${trigger === 'battery' ? '电量' : trigger === 'off_route' ? '偏航位置' : trigger === 'closed' ? '封路' : '交通'}场景重新规划`);
  setStatus(`动态重规划中 · ${runId}`, 'live');

  try {
    const options = {
      route_mode: a2RouteMode(),
      avoid_highway: Boolean($('avoidHighway')?.checked),
      avoid_traffic: true,
      ...trafficRequestOptions(),
      ...preference,
      vehicle
    };
    if (trigger === 'battery') {
      options.require_charging = true;
      options.vehicle_range_km = readOptionalNumber('vehicleRange');
    }
    const response = await fetch('/api/v1/routes/reroute', {
      method: 'POST',
      headers: { Accept: 'application/json', 'Content-Type': 'application/json' },
      body: JSON.stringify({
        dataset: ACTIVE_NETWORK_DATASET,
        algorithm: $('algorithm').value,
        route_count: 1,
        candidate_strategy: 'objectives',
        start: { lat: start[0], lon: start[1] },
        end: { lat: endCoords[0], lon: endCoords[1] },
        trigger,
        previous_edge_ids: previousEdgeIds,
        previous_edge_id: previousEdgeId,
        traffic_events: customTrafficEventPayload(),
        options
      })
    });
    const payload = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(payload.error || `重规划 HTTP ${response.status}`);
    if (activeRerouteRunId !== runId) return;
    const wasDriving = driving;
    cancelAnimations();
    Object.entries(payload.nodes || {}).forEach(([key, coords]) => { backendNodes[key] = [Number(coords.lat), Number(coords.lon)]; });
    startKey = payload.start?.id || startKey;
    endKey = payload.end?.id || endKey;
    activeRoute = Array.isArray(payload.path) ? payload.path : [];
    activeRouteSource = 'single';
    activeRouteEdges = Array.isArray(payload.edges) ? payload.edges : [];
    activeRouteEnergy = energyFromPayload(payload);
    lastTrafficDiagnostics = payload.multi_route || null;
    lastSearchStats = { expanded: payload.expanded || 0, elapsed: Number(payload.server_ms) || 0 };
    layers.search.clearLayers();
    layers.searchFrontier.clearLayers();
    clearMultiRouteResult();
    clearExternalRouteResult();
    document.querySelector('.workspace')?.classList.add('route-planned');
    rememberRouteHistory({ algorithm: $('algorithm').value, mode: `${$('routeMode').value} · 重规划` });
    setRouteSummaryCollapsed(false);
    draw();
    updateMetrics(true);
    setText('resultBadge', '已规划');
    fitRouteToMap();
    renderRerouteResult(runId, payload);
    setText('trafficExperimentStatus', `${runId} · 重规划完成 · ${trigger}`);
    setStatus(`动态重规划完成 · ${runId}`, 'ready');
    if (wasDriving) drive();
  } catch (error) {
    if (activeRerouteRunId !== runId) return;
    if (driving && driveState) {
      driveState.paused = false;
      driveState.lastAt = performance.now();
      const pause = $('drivePauseBtn');
      if (pause) pause.textContent = '暂停';
      setText('resultBadge', '行驶中');
    }
    setText('trafficExperimentStatus', `${runId} · 重规划失败 · ${error.message}`);
    if (!driveState) {
      markRouteFailure(`重规划失败 · ${error.message}`);
    }
    setStatus(`动态重规划失败 · ${runId} · ${error.message}${trigger === 'battery' ? '（低电量重规划需要路网含充电站数据）' : ''}`, 'error');
  } finally {
    if (activeRerouteRunId === runId) {
      if (!driveState) {
        busy = false;
        setButtons(false);
      }
      syncTrafficControls();
    }
  }
}

function multiRouteGeometry(candidate) {
  return (Array.isArray(candidate?.geometry) ? candidate.geometry : [])
    .map((position) => [Number(position.lat), Number(position.lon)])
    .filter(([lat, lon]) => Number.isFinite(lat) && Number.isFinite(lon));
}

function multiRouteDurationLabel(seconds) {
  const value = Number(seconds);
  if (!Number.isFinite(value)) return '—';
  if (value >= 3600) return `${(value / 3600).toFixed(1)} h`;
  return `${Math.max(1, Math.round(value / 60))} min`;
}

function multiRouteCandidateLabel(candidate, index) {
  return candidate?.label || candidate?.name || candidate?.id || candidate?.route_id || `候选路线 ${index + 1}`;
}

function multiRoutePreferredIndex(candidates, routeMode) {
  const profileByMode = {
    '最快': 'fastest',
    '最短': 'shortest',
    '少红绿灯': 'signals',
    '风景': 'scenic',
    '省油': 'fastest',
    '省能耗': 'fastest'
  };
  const profile = profileByMode[routeMode];
  if (!profile) return 0;
  const matched = candidates.findIndex((candidate) => {
    const ids = Array.isArray(candidate?.profile_ids) ? candidate.profile_ids : [];
    return ids.includes(profile) || candidate?.id === profile || candidate?.route_id === profile;
  });
  return matched >= 0 ? matched : 0;
}

function multiRouteEdgeId(edge, edgeIds, index) {
  const raw = edge?.edge_order ?? edge?.edge_id ?? edgeIds?.[index];
  const value = Number(raw);
  return Number.isFinite(value) ? value : null;
}

function multiRouteLatLng(position) {
  const lat = Number(position?.lat);
  const lon = Number(position?.lon);
  return Number.isFinite(lat) && Number.isFinite(lon) ? [lat, lon] : null;
}

function multiRouteEdgeSet(candidate) {
  const ids = Array.isArray(candidate?.edge_ids) ? candidate.edge_ids : [];
  return new Set(ids.map(Number).filter(Number.isFinite));
}

function multiRouteReferenceIndex() {
  const index = multiRouteCandidates.findIndex((candidate) =>
    Array.isArray(candidate?.profile_ids) && candidate.profile_ids.includes('fastest'));
  return index >= 0 ? index : 0;
}

function multiRouteDiffRuns(candidate, referenceEdgeIds) {
  const edges = Array.isArray(candidate?.edges) ? candidate.edges : [];
  const edgeIds = Array.isArray(candidate?.edge_ids) ? candidate.edge_ids : [];
  const runs = [];
  let run = null;
  edges.forEach((edge, index) => {
    const edgeId = multiRouteEdgeId(edge, edgeIds, index);
    if (edgeId == null || referenceEdgeIds.has(edgeId)) {
      run = null;
      return;
    }
    const points = (Array.isArray(edge.geometry) ? edge.geometry : []).map(multiRouteLatLng).filter(Boolean);
    if (points.length < 2) {
      run = null;
      return;
    }
    if (!run) {
      run = [];
      runs.push(run);
    }
    points.forEach(([lat, lon]) => {
      const last = run[run.length - 1];
      if (!last || last[0] !== lat || last[1] !== lon) run.push([lat, lon]);
    });
  });
  return runs.filter((points) => points.length >= 2);
}

function syncDockActions() {
  const actions = $('dockActions');
  if (!actions) return;
  actions.hidden = dockPageState !== 'summary' || activeRoute.length < 2;
}

function setDockTabState() {
  syncDockActions();
}

function setDockPage(page) {
  const next = 'summary';
  dockPageState = next;
  const dock = $('routeDock');
  if (dock) dock.dataset.page = next;
  document.querySelectorAll('[data-dock-page]').forEach((section) => {
    section.hidden = section.dataset.dockPage !== next;
  });
  setText('resultBadge', activeRoute.length > 1 ? '已规划' : '待规划');
  syncDockActions();
  window.setTimeout(refreshMapSize, 120);
}

function openDock(page = 'summary') {
  const dock = $('routeDock');
  if (!dock) return;
  dock.hidden = false;
  if (!dockHeightManual) applyDefaultDockHeight();
  document.querySelector('.workspace')?.classList.add('route-dock-open');
  setDockTabState();
  setDockPage('summary');
}

const DOCK_DEFAULT_HEIGHT = 245;
const DOCK_COMPACT_HEIGHT = 220;
const DOCK_MIN_HEIGHT = 200;
let dockHeightManual = false;

function dockMaxHeight() {
  return Math.max(DOCK_MIN_HEIGHT, Math.min(window.innerHeight * 0.82, 900));
}

function setDockHeight(height) {
  const dock = $('routeDock');
  if (!dock) return;
  const next = Math.round(Math.max(DOCK_MIN_HEIGHT, Math.min(dockMaxHeight(), Number(height) || DOCK_DEFAULT_HEIGHT)));
  dock.style.setProperty('--dock-height', `${next}px`);
}

function applyDefaultDockHeight() {
  const energyVisible = !$('energySummary')?.hidden;
  setDockHeight(energyVisible ? DOCK_DEFAULT_HEIGHT : DOCK_COMPACT_HEIGHT);
}

function initDockResize() {
  const dock = $('routeDock');
  const handle = $('dockResizeHandle');
  if (!dock || !handle) return;
  let startY = 0;
  let startHeight = 0;
  let dragging = false;
  handle.addEventListener('pointerdown', (event) => {
    if (event.button !== 0) return;
    event.preventDefault();
    dragging = true;
    startY = event.clientY;
    startHeight = dock.getBoundingClientRect().height;
    handle.classList.add('is-dragging');
    handle.setPointerCapture?.(event.pointerId);
  });
  handle.addEventListener('pointermove', (event) => {
    if (!dragging) return;
    setDockHeight(startHeight + (startY - event.clientY));
  });
  const finish = () => {
    if (!dragging) return;
    dragging = false;
    dockHeightManual = true;
    handle.classList.remove('is-dragging');
  };
  handle.addEventListener('pointerup', finish);
  handle.addEventListener('pointercancel', finish);
  handle.addEventListener('dblclick', () => {
    dockHeightManual = false;
    applyDefaultDockHeight();
  });
  window.addEventListener('resize', () => {
    if (dockHeightManual) setDockHeight(dock.getBoundingClientRect().height);
    else applyDefaultDockHeight();
  });
}

function closeDock() {
  const dock = $('routeDock');
  if (dock) dock.hidden = true;
  document.querySelector('.workspace')?.classList.remove('route-dock-open');
}

function renderMultiRouteMap() {
  layers.multiRoute.clearLayers();
  layers.multiRouteDiff.clearLayers();
  if (!multiRouteCandidates.length) return;

  const order = multiRouteCandidates
    .map((_, index) => index)
    .sort((left, right) => Number(left === selectedMultiRouteIndex) - Number(right === selectedMultiRouteIndex));
  order.forEach((index) => {
    const coordinates = multiRouteGeometry(multiRouteCandidates[index]);
    if (coordinates.length < 2) return;
    const selected = index === selectedMultiRouteIndex;
    const color = MULTI_ROUTE_COLORS[index % MULTI_ROUTE_COLORS.length];
    L.polyline(coordinates, {
      color,
      weight: selected ? 10 : 6,
      opacity: selected ? .96 : .78,
      lineCap: 'round',
      lineJoin: 'round',
      dashArray: selected ? null : '9 7',
      className: 'multi-route-line',
      interactive: false
    }).addTo(layers.multiRoute);
    if (selected) {
      L.polyline(coordinates, {
        color: '#fff1c7',
        weight: 3,
        opacity: .9,
        dashArray: '10 12',
        lineCap: 'round',
        lineJoin: 'round',
        className: 'multi-route-flow',
        interactive: false
      }).addTo(layers.multiRoute);
    }
  });

  if (multiRouteCandidates.length < 2) return;
  const referenceIndex = multiRouteReferenceIndex();
  const referenceEdges = multiRouteEdgeSet(multiRouteCandidates[referenceIndex]);
  multiRouteCandidates.forEach((candidate, index) => {
    if (index === referenceIndex) return;
    const selected = index === selectedMultiRouteIndex;
    multiRouteDiffRuns(candidate, referenceEdges).forEach((points) => {
      L.polyline(points, {
        color: '#12262b',
        weight: selected ? 3.5 : 2.5,
        opacity: selected ? .85 : .45,
        dashArray: selected ? '3 9' : '2 9',
        lineCap: 'round',
        lineJoin: 'round',
        className: 'multi-route-diff-line',
        interactive: false
      }).addTo(layers.multiRouteDiff);
    });
  });
}

function multiRouteMetricTags(candidate) {
  const tags = [];
  const push = (value, label) => {
    const number = Number(value);
    if (Number.isFinite(number) && number > 0) tags.push(`${label} ${Math.round(number)}`);
  };
  push(candidate?.signal_count, '红绿灯');
  push(candidate?.scenic_unique_poi_count ?? candidate?.scenic_count, '景点');
  push(candidate?.charging_unique_poi_count ?? candidate?.charging_count, '充电');
  const energy = Number(candidate?.estimated_energy_kwh);
  if (Number.isFinite(energy) && energy > 0) tags.push(`${energy.toFixed(1)} kWh`);
  return tags;
}

function multiRoutePercent(value) {
  const number = Number(value);
  if (!Number.isFinite(number)) return '';
  const percent = Math.max(0, number * 100);
  return `${percent >= 99.95 ? '100' : percent.toFixed(1).replace(/\.0$/, '')}%`;
}

function multiRouteDeltaLabel(candidate) {
  const comparison = candidate?.comparison || {};
  const distance = Number(comparison.distance_delta_m);
  const time = Number(comparison.estimated_time_delta_s);
  const parts = [];
  if (Number.isFinite(distance) && Math.abs(distance) >= 1) {
    parts.push(`${distance > 0 ? '+' : '−'}${(Math.abs(distance) / 1000).toFixed(1)} km`);
  }
  if (Number.isFinite(time) && Math.abs(time) >= 30) {
    parts.push(`${time > 0 ? '+' : '−'}${Math.max(1, Math.round(Math.abs(time) / 60))} min`);
  }
  return parts.join(' · ');
}

function multiRouteDeltaTone(candidate) {
  const time = Number(candidate?.comparison?.estimated_time_delta_s);
  if (!Number.isFinite(time) || Math.abs(time) < 30) return '';
  return time > 0 ? 'is-worse' : 'is-better';
}

function multiRouteRecommendedIndex() {
  if (!multiRouteCandidates.length) return -1;
  const metrics = multiRouteCandidates.map((candidate) => ({
    candidate,
    time: Number(candidate.estimated_time_s),
    distance: Number(candidate.distance_m),
    signals: Number(candidate.signal_count),
    energy: Number(candidate.estimated_energy_kwh)
  }));
  const eligible = metrics.filter((item) => item.candidate?.quality?.constraint_satisfied !== false);
  const pool = eligible.length ? eligible : metrics;
  const minTime = Math.min(...pool.map((item) => (Number.isFinite(item.time) && item.time > 0 ? item.time : Infinity)));
  const minDistance = Math.min(...pool.map((item) => (Number.isFinite(item.distance) && item.distance > 0 ? item.distance : Infinity)));
  const minSignals = Math.min(...pool.map((item) => (Number.isFinite(item.signals) ? item.signals : Infinity)));
  const minEnergy = Math.min(...pool.map((item) => (Number.isFinite(item.energy) && item.energy > 0 ? item.energy : Infinity)));
  let bestIndex = metrics.indexOf(pool[0]);
  let bestScore = Infinity;
  pool.forEach((item) => {
    const timeScore = Number.isFinite(minTime) ? (Number.isFinite(item.time) ? item.time / minTime : 1) : 1;
    const distanceScore = Number.isFinite(minDistance) ? (Number.isFinite(item.distance) ? item.distance / minDistance : 1) : 1;
    const signalScore = Number.isFinite(minSignals) ? (Number.isFinite(item.signals) ? item.signals / Math.max(1, minSignals) : 1) : 1;
    const energyScore = Number.isFinite(minEnergy) ? (Number.isFinite(item.energy) ? item.energy / minEnergy : 1) : 1;
    const score = timeScore * .45 + distanceScore * .25 + signalScore * .15 + energyScore * .15;
    if (score < bestScore) {
      bestScore = score;
      bestIndex = metrics.indexOf(item);
    }
  });
  return bestIndex;
}

function renderRouteRecommendation(recommendedIndex) {
  const section = $('routeRecommendation');
  const compareWrap = $('routeCompareWrap');
  const compareBody = $('routeCompareBody');
  if (!section || !compareWrap || !compareBody) return;
  if (!multiRouteCandidates.length) {
    section.hidden = true;
    compareWrap.hidden = true;
    return;
  }
  const recommended = multiRouteCandidates[recommendedIndex] || multiRouteCandidates[0];
  const index = multiRouteCandidates.indexOf(recommended);
  const label = multiRouteCandidateLabel(recommended, index);
  const fastestIndex = multiRouteCandidates.reduce((best, candidate, current) => {
    const time = Number(candidate.estimated_time_s);
    const bestTime = Number(multiRouteCandidates[best]?.estimated_time_s);
    return Number.isFinite(time) && (!Number.isFinite(bestTime) || time < bestTime) ? current : best;
  }, 0);
  const fastest = multiRouteCandidates[fastestIndex];
  const fastestLabel = multiRouteCandidateLabel(fastest, fastestIndex);
  const timeDelta = Number(recommended.estimated_time_s) - Number(fastest.estimated_time_s);
  const distanceDelta = Number(recommended.distance_m) - Number(fastest.distance_m);
  const signalDelta = Number(recommended.signal_count) - Number(fastest.signal_count);
  const reasons = [];
  if (Math.abs(distanceDelta) >= 100) reasons.push(`比${fastestLabel}${distanceDelta < 0 ? '少' : '多'} ${Math.abs(distanceDelta / 1000).toFixed(1)} km`);
  if (Math.abs(timeDelta) >= 30) reasons.push(`${timeDelta > 0 ? '多' : '少'} ${Math.max(1, Math.round(Math.abs(timeDelta) / 60))} min`);
  if (Number.isFinite(signalDelta) && signalDelta !== 0) reasons.push(`红绿灯${signalDelta < 0 ? '少' : '多'} ${Math.abs(signalDelta)} 个`);
  setText('recommendedRouteName', label);
  setText('recommendedRouteReason', reasons.length
    ? `综合耗时、距离、红绿灯和能耗评分最高；${reasons.join('，')}。`
    : '综合耗时、距离、红绿灯和能耗评分最高，且没有触发硬约束冲突。');
  section.hidden = false;

  compareBody.innerHTML = multiRouteCandidates.map((candidate, current) => {
    const distance = Number(candidate.distance_m);
    const time = Number(candidate.estimated_time_s);
    const signals = Number(candidate.signal_count);
    const energy = Number(candidate.estimated_energy_kwh);
    const selected = current === selectedMultiRouteIndex;
    return `<tr class="${current === recommendedIndex ? 'is-recommended' : ''}${selected ? ' is-selected' : ''}">
      <td><i class="route-compare-dot" style="--route-color:${MULTI_ROUTE_COLORS[current % MULTI_ROUTE_COLORS.length]}"></i>${escapeHtml(multiRouteCandidateLabel(candidate, current))}${current === recommendedIndex ? '<em>推荐</em>' : ''}</td>
      <td>${Number.isFinite(distance) ? (distance / 1000).toFixed(2) : '—'} km</td>
      <td>${escapeHtml(multiRouteDurationLabel(time))}</td>
      <td>${Number.isFinite(signals) ? signals : '—'}</td>
      <td>${Number.isFinite(energy) ? `${energy.toFixed(1)} kWh` : '—'}</td>
    </tr>`;
  }).join('');
  compareWrap.hidden = false;
}

function renderMultiRouteMapLegend() {
  const legend = $('multiRouteMapLegend');
  if (!legend) return;
  const visibleExternal = externalRouteResults.filter((item) =>
    item?.status === 'ok' && selectedExternalProviders.has(item.provider) && externalRouteCoordinates(item).length > 1);
  if (multiRouteCandidates.length < 2 && !visibleExternal.length) {
    legend.hidden = true;
    legend.innerHTML = '';
    return;
  }
  const multiRows = multiRouteCandidates.map((candidate, index) => {
    const distance = Number(candidate.distance_m);
    const selected = index === selectedMultiRouteIndex;
    return `<button type="button" class="map-legend-item${selected ? ' is-active' : ''}" data-map-legend-index="${index}" aria-pressed="${selected}">
      <i style="--route-color:${MULTI_ROUTE_COLORS[index % MULTI_ROUTE_COLORS.length]}"></i>
      <span>${escapeHtml(multiRouteCandidateLabel(candidate, index))}</span>
      <small>${Number.isFinite(distance) ? `${(distance / 1000).toFixed(1)} km` : ''}</small>
    </button>`;
  }).join('');
  const externalRows = visibleExternal.map((item) => {
    const provider = item.provider === 'osrm' ? 'OSRM' : item.provider === 'valhalla' ? 'Valhalla' : (item.provider || '外部服务');
    const distance = Number(item.distance_m);
    return `<div class="map-legend-item is-static">
      <i style="--route-color:${EXTERNAL_ROUTE_COLORS[item.provider] || '#6f789e'}"></i>
      <span>${escapeHtml(provider)}</span>
      <small>${Number.isFinite(distance) ? `${(distance / 1000).toFixed(1)} km` : ''}</small>
    </div>`;
  }).join('');
  legend.hidden = false;
  legend.innerHTML = `<span class="map-legend-title">路线图例</span>${multiRows}${visibleExternal.length ? `<span class="map-legend-sep">外部路线</span>${externalRows}` : ''}${multiRouteCandidates.length >= 2 ? '<span class="map-legend-diff"><i></i>差异路段</span>' : ''}`;
}

function renderPreferenceReport(candidate) {
  const element = $('preferenceReport');
  if (!element) return;
  const report = candidate?.preference_report;
  if (!report) {
    element.hidden = true;
    element.textContent = '';
    return;
  }
  const labels = {
    avoid_highway: '禁高速',
    avoid_toll: '避收费',
    hard_avoid_traffic: '硬避堵',
    prefer_scenic: '风景偏好',
    prefer_charging: '充电偏好',
    avoid_traffic: '避堵偏好'
  };
  const chips = [];
  Object.entries(report.hard || {}).forEach(([key, info]) => {
    if (!info?.requested) return;
    const violation = Number(info.violation_m);
    chips.push(`<span class="pref-chip${info.satisfied ? ' is-ok' : ' is-bad'}">${escapeHtml(labels[key] || key)} ${info.satisfied ? '满足' : '未满足'}${Number.isFinite(violation) && violation > 0 ? ` · 违反 ${Math.round(violation)} m` : ''}</span>`);
  });
  Object.entries(report.soft || {}).forEach(([key, info]) => {
    if (!info?.requested) return;
    const time = Number(info.time_delta_pct);
    const reason = info.reason ? ` · ${info.reason}` : '';
    const timeText = Number.isFinite(time) && Math.abs(time) >= 0.1 ? ` · 时间 ${time >= 0 ? '+' : ''}${time.toFixed(1)}%` : '';
    chips.push(`<span class="pref-chip${info.accepted ? ' is-ok' : ' is-warn'}">${escapeHtml(labels[key] || key)} ${info.accepted ? '已生效' : '未生效'}${escapeHtml(timeText)}${escapeHtml(reason)}</span>`);
  });
  const cost = report.hard_cost;
  if (cost) {
    const time = Number(cost.time_delta_pct);
    const distance = Number(cost.distance_delta_pct);
    if (Number.isFinite(time) && Math.abs(time) >= 0.1) chips.push(`<span class="pref-chip">时间代价 +${time.toFixed(1)}%</span>`);
    if (Number.isFinite(distance) && Math.abs(distance) >= 0.1) chips.push(`<span class="pref-chip">距离代价 +${distance.toFixed(1)}%</span>`);
  }
  if (report.changed_vs_baseline === true) chips.push('<span class="pref-chip is-ok">相对基线已改道</span>');
  else if (report.changed_vs_baseline === false) chips.push('<span class="pref-chip">未改道</span>');
  const budget = candidate?.quality?.budget;
  if (budget && typeof budget === 'object') {
    if (budget.within_time === false) chips.push('<span class="pref-chip is-bad">超出时间预算</span>');
    if (budget.within_distance === false) chips.push('<span class="pref-chip is-bad">超出距离预算</span>');
    if (budget.fallback === true) chips.push('<span class="pref-chip is-warn">预算回退</span>');
  }
  element.hidden = chips.length === 0;
  element.innerHTML = chips.length
    ? `<span class="pref-title">偏好结果</span><div class="pref-chips">${chips.join('')}</div>`
    : '<span class="pref-title">偏好结果</span><div class="pref-chips"><span class="pref-chip">当前没有额外约束生效</span></div>';
}

function renderMultiRoutePanel() {
  const section = $('multiRouteSection');
  const list = $('multiRouteList');
  if (!section || !list) return;
  section.hidden = false;
  const referenceIndex = multiRouteReferenceIndex();
  const reference = multiRouteCandidates[referenceIndex];
  const referenceLabel = reference ? multiRouteCandidateLabel(reference, referenceIndex) : '最快';
  const recommendedIndex = multiRouteRecommendedIndex();

  setText('dockSource', 'A* 多路径');
  setText('dockCount', `${multiRouteCandidates.length} 条`);
  setText('dockRef', `参考 ${referenceLabel}`);
  setText('dockCost', Number.isFinite(multiRouteServerMs) ? `${Math.round(multiRouteServerMs)} ms` : '—');

  list.innerHTML = multiRouteCandidates.map((candidate, index) => {
    const distance = Number(candidate.distance_m);
    const distanceLabel = Number.isFinite(distance) ? (distance / 1000).toFixed(2) : '—';
    const selected = index === selectedMultiRouteIndex;
    const isReference = index === referenceIndex;
    const tags = multiRouteMetricTags(candidate);
    if (candidate.quality?.constraint_satisfied === false) tags.push('约束未满足');
    else if (candidate.quality?.accepted_fallback) tags.push('回退基线');
    const battery = Number(candidate.battery_percent_used);
    if (Number.isFinite(battery) && battery > 0) tags.push(`耗电 ${battery.toFixed(0)}%`);
    const delta = multiRouteDeltaLabel(candidate);
    return `
      <button type="button" class="multi-route-item${selected ? ' is-selected' : ''}${index === recommendedIndex ? ' is-recommended' : ''}" data-multi-route-index="${index}" style="--multi-route-color:${MULTI_ROUTE_COLORS[index % MULTI_ROUTE_COLORS.length]}" aria-pressed="${selected}">
        <span class="multi-route-name">${escapeHtml(multiRouteCandidateLabel(candidate, index))}${index === recommendedIndex ? '<em class="multi-route-recommend-tag">推荐</em>' : ''}</span>
        <span class="multi-route-flag">${selected ? '✓ 已选' : (isReference ? '参考' : '')}</span>
        <span class="multi-route-figures"><b>${distanceLabel}</b><small>km</small><em>${escapeHtml(multiRouteDurationLabel(candidate.estimated_time_s))}</em></span>
        <span class="multi-route-delta ${multiRouteDeltaTone(candidate)}">${escapeHtml(delta || '参考路线')}</span>
        <span class="multi-route-tags">${tags.map((tag) => `<span>${escapeHtml(tag)}</span>`).join('')}</span>
        <span class="multi-route-action" data-drive-index="${index}">沿此路线行驶 →</span>
      </button>`;
  }).join('');

  const legend = $('multiRouteLegend');
  if (legend) legend.hidden = multiRouteCandidates.length < 2;
  setText('multiRouteReference', `参考：${referenceLabel}`);

  const current = multiRouteCandidates[selectedMultiRouteIndex];
  const deltas = $('multiRouteDeltas');
  if (deltas) {
    const chips = [];
    if (current) {
      const comparison = current.comparison || {};
      const shared = Number(comparison.shared_distance_ratio);
      const unique = Number(comparison.unique_distance_m);
      if (Number.isFinite(shared)) chips.push(`重合 <b>${multiRoutePercent(shared)}</b>`);
      if (Number.isFinite(unique)) chips.push(`差异 <b>${(unique / 1000).toFixed(1)} km</b>`);
      const energyDelta = Number(comparison.estimated_energy_delta_kwh);
      if (Number.isFinite(energyDelta) && Math.abs(energyDelta) >= 0.05) {
        chips.push(`能耗 <b>${energyDelta > 0 ? '+' : '−'}${Math.abs(energyDelta).toFixed(1)} kWh</b>`);
      }
      const signalDelta = Number(comparison.signal_count_delta);
      if (Number.isFinite(signalDelta) && signalDelta !== 0) {
        chips.push(`红绿灯 <b>${signalDelta > 0 ? '+' : '−'}${Math.abs(signalDelta)}</b>`);
      }
      const scenicDelta = Number(comparison.scenic_unique_poi_count_delta);
      if (Number.isFinite(scenicDelta) && scenicDelta !== 0) {
        chips.push(`景点 <b>${scenicDelta > 0 ? '+' : '−'}${Math.abs(scenicDelta)}</b>`);
      }
    }
    deltas.innerHTML = chips.map((chip) => `<span>${chip}</span>`).join('');
  }

  setText('multiRouteHint', multiRouteCandidates.length === 1
    ? `${activeMultiRouteRunId || '—'} · 当前起终点只有一条合理路线（四个目标重合），未生成额外备选`
    : `${activeMultiRouteRunId || '—'} · 点击卡片或图例选中路线，再点起点气泡模拟行驶；也可直接点“沿此路线行驶”`);
  renderPreferenceReport(current);
  renderRouteRecommendation(recommendedIndex);
  renderMultiRouteMapLegend();
  setDockTabState();
}

function renderMultiRouteError(runId, error) {
  const section = $('multiRouteSection');
  const list = $('multiRouteList');
  if (!section || !list) return;
  section.hidden = false;
  layers.multiRouteDiff.clearLayers();
  openStage('alternatives');
  ['dockSource', 'dockCount', 'dockRef', 'dockCost'].forEach((id) => {
    const element = $(id);
    if (element) element.hidden = true;
  });
  setText('multiRouteStatus', '查询失败');
  setText('resultBadge', '查询失败');
  setText('routeHint', `多路径查询失败 · ${error.message || '请重试'}`);
  const legend = $('multiRouteLegend');
  if (legend) legend.hidden = true;
  const recommendation = $('routeRecommendation');
  if (recommendation) recommendation.hidden = true;
  const compareWrap = $('routeCompareWrap');
  if (compareWrap) compareWrap.hidden = true;
  renderMultiRouteMapLegend();
  list.innerHTML = `<div class="multi-route-error"><strong>本次多路径请求失败</strong><small>${escapeHtml(error?.message || '多路径服务未返回可用结果')}</small></div>`;
  setText('multiRouteHint', `${runId} · 失败状态属于本次请求`);
}

function clearMultiRouteResult() {
  if (multiRouteAbortController) multiRouteAbortController.abort();
  multiRouteAbortController = null;
  activeMultiRouteRunId = null;
  multiRouteCandidates = [];
  selectedMultiRouteIndex = -1;
  multiRouteServerMs = null;
  layers.multiRoute.clearLayers();
  layers.multiRouteDiff.clearLayers();
  const section = $('multiRouteSection');
  const list = $('multiRouteList');
  if (section) section.hidden = true;
  if (list) list.innerHTML = '';
  const legend = $('multiRouteLegend');
  if (legend) legend.hidden = true;
  const deltas = $('multiRouteDeltas');
  if (deltas) deltas.innerHTML = '';
  const report = $('preferenceReport');
  if (report) {
    report.hidden = true;
    report.textContent = '';
  }
  const recommendation = $('routeRecommendation');
  if (recommendation) recommendation.hidden = true;
  const compareWrap = $('routeCompareWrap');
  if (compareWrap) compareWrap.hidden = true;
  renderMultiRouteMapLegend();
  setText('multiRouteStatus', '未调用');
  setText('multiRouteHint', '选择起终点后，点击“生成备选路线”调用多路径接口。');
  closeDock();
  setDockTabState();
}

function selectMultiRouteCandidate(index) {
  const nextIndex = Number(index);
  if (!Number.isInteger(nextIndex) || !multiRouteCandidates[nextIndex]) return;
  const candidate = multiRouteCandidates[nextIndex];
  applyCandidateRoute(candidate, nextIndex, { openSummary: false });
  renderMultiRouteMap();
  renderMultiRoutePanel();
  setStatus(`已选中 ${multiRouteCandidateLabel(candidate, nextIndex)} · 点起点气泡可模拟行驶`, 'ready');
}

function applyCandidateRoute(candidate, index, options = {}) {
  if (!candidate) return false;
  const path = Array.isArray(candidate.path) ? candidate.path : [];
  if (path.length < 2) return false;
  const label = multiRouteCandidateLabel(candidate, index);
  selectedMultiRouteIndex = index;
  activeRoute = path;
  activeRouteSource = 'multi';
  activeRouteEdges = Array.isArray(candidate.edges) ? candidate.edges : [];
  activeRouteEnergy = energyFromCandidate(candidate);
  lastSearchStats = { expanded: null, elapsed: Number(multiRouteServerMs) || 0 };
  document.querySelector('.workspace')?.classList.add('route-planned');
  rememberRouteHistory({ algorithm: 'A*', mode: label });
  updateMetrics(true);
  setText('resultBadge', '已规划');
  setText('strategyLabel', `多路径 · ${label}`);
  $('routeProgress').style.width = '0%';
  setText('progressValue', '0%');
  setText('routeHint', `已选择 ${label} · 点击起点气泡“模拟行驶”开始动画`);
  draw();
  if (options.openSummary !== false) openDock('summary');
  syncDockActions();
  return true;
}

async function startCandidateDrive(index) {
  const candidate = multiRouteCandidates[index];
  if (!candidate || busy) return;
  if (!applyCandidateRoute(candidate, index)) {
    setStatus('该候选路线缺少节点序列，无法开始行驶', 'error');
    return;
  }
  await drive();
}

function multiRouteEdgeSignature(candidate) {
  const edges = Array.isArray(candidate?.edges) ? candidate.edges : [];
  const ids = edges.map((edge) => String(edge?.edge_id ?? edge?.edge_order ?? edge?.id ?? '')).join(',');
  return `${edges.length}|${ids.slice(0, 240)}|${ids.slice(-240)}`;
}

function mergeMultiRouteCandidates(primary, fallback, limit = 4) {
  const merged = [];
  const seen = new Set();
  [...primary, ...fallback].forEach((candidate) => {
    if (!candidate || !Array.isArray(candidate.path) || candidate.path.length < 2) return;
    const signature = multiRouteEdgeSignature(candidate);
    if (seen.has(signature)) return;
    seen.add(signature);
    merged.push(candidate);
  });
  return merged.slice(0, limit);
}

async function fillMultiRouteAlternatives(runId, baseCandidates, controller, requestPayload, baseServerMs) {
  const count = baseCandidates.length;
  setText('multiRouteHint', `${runId} · 已返回 ${count} 条，正在后台补足备选路线`);
  try {
    const fallback = await window.G4MultiRouteApi.plan(requestPayload('alternatives'), { signal: controller.signal });
    if (activeMultiRouteRunId !== runId) return;
    const merged = mergeMultiRouteCandidates(baseCandidates, fallback.candidates || []);
    if (merged.length <= count) {
      setText('multiRouteHint', `${runId} · 当前起终点只有一条合理路线（四个目标与 alternatives 重合），未生成额外备选`);
      setText('multiRouteStatus', '完成');
      return;
    }
    const selectedId = multiRouteCandidates[selectedMultiRouteIndex]?.id;
    multiRouteCandidates = merged;
    const preserved = selectedId == null
      ? -1
      : merged.findIndex((candidate) => String(candidate.id) === String(selectedId));
    if (preserved >= 0) selectedMultiRouteIndex = preserved;
    multiRouteServerMs = baseServerMs + (Number(fallback.server_ms) || 0);
    renderMultiRouteMap();
    renderMultiRoutePanel();
    setText('multiRouteHint', `${runId} · 已补足到 ${merged.length} 条候选`);
    setText('multiRouteStatus', '完成');
    setStatus(`备选路线已补足 · ${merged.length} 条`, 'ready');
  } catch (error) {
    if (error?.code !== 'ABORTED') setText('multiRouteHint', `${runId} · 补足失败，保留 ${count} 条候选`);
  }
}

async function runMultiRoute() {
  if (busy) return;
  if (!startCoords || !endCoords) {
    setStatus('请先在地图上点击起点和终点');
    return;
  }
  if (!window.G4MultiRouteApi) {
    setStatus('多路径接口适配层未加载', 'error');
    return;
  }

  let vehicle;
  let preference;
  try {
    vehicle = readVehicleOptions();
    preference = readPreferenceOptions();
  } catch (error) {
    setStatus(`参数错误 · ${error.message}`, 'ready');
    return;
  }

  clearMultiRouteResult();
  const runId = `multi-${Date.now()}-${String(++multiRouteRunSequence).padStart(3, '0')}`;
  activeMultiRouteRunId = runId;
  multiRouteAbortController = new AbortController();
  const button = $('multiRouteBtn');
  if (button) button.disabled = true;
  const section = $('multiRouteSection');
  if (section) section.hidden = false;
  setText('multiRouteStatus', '请求中');
  setText('multiRouteHint', `${runId} · 正在调用多路径服务`);
  setStatus(`多路径请求中 · ${runId}`, 'live');

  const selectedMode = $('routeMode')?.value;
  const routeMode = selectedMode === '省油' ? '省能耗' : selectedMode;
  const routeOptions = {
    route_mode: routeMode,
    avoid_highway: Boolean($('avoidHighway')?.checked),
    avoid_traffic: Boolean($('avoidTraffic')?.checked),
    ...trafficRequestOptions(),
    ...preference,
    vehicle,
    prefer_scenic: Boolean($('preferScenic')?.checked) || routeMode === '风景'
  };
  const requestPayload = (strategy) => ({
    dataset: ACTIVE_NETWORK_DATASET,
    algorithm: 'A*',
    route_count: 4,
    candidate_strategy: strategy,
    start: { lat: startCoords[0], lon: startCoords[1] },
    end: { lat: endCoords[0], lon: endCoords[1] },
    traffic_events: customTrafficEventPayload(),
    options: routeOptions
  });
  try {
    const payload = await window.G4MultiRouteApi.plan(requestPayload('objectives'), { signal: multiRouteAbortController.signal });
    if (activeMultiRouteRunId !== runId) return;
    const controller = multiRouteAbortController;
    const candidates = Array.isArray(payload.candidates) ? payload.candidates : [];
    const totalServerMs = Number(payload.server_ms) || 0;
    multiRouteCandidates = candidates;
    if (!multiRouteCandidates.length) throw new Error('多路径接口返回 0 条候选路线');
    lastTrafficDiagnostics = payload.multi_route || null;
    selectedMultiRouteIndex = multiRoutePreferredIndex(multiRouteCandidates, routeMode);
    multiRouteServerMs = totalServerMs;
    Object.entries(payload.nodes || {}).forEach(([key, coords]) => {
      backendNodes[key] = [Number(coords.lat), Number(coords.lon)];
    });
    startKey = payload.start?.id || startKey;
    endKey = payload.end?.id || endKey;
    startCoords = startKey ? point(startKey) : startCoords;
    endCoords = endKey ? point(endKey) : endCoords;
    setFieldValue('startNode', `${formatNodeId(startKey)} · 已吸附道路节点`);
    setFieldValue('endNode', `${formatNodeId(endKey)} · 已吸附道路节点`);
    updateNavStopSummary();
    renderMultiRouteMap();
    renderMultiRoutePanel();
    renderTrafficSummary();
    setText('multiRouteStatus', multiRouteCandidates.length < 4 ? '完成 · 补足中' : '完成');
    openStage('alternatives');
    const allCoordinates = multiRouteCandidates.flatMap(multiRouteGeometry);
    if (allCoordinates.length > 1) {
      map.fitBounds(L.latLngBounds(allCoordinates), {
        paddingTopLeft: [70, 70],
        paddingBottomRight: [70, 300],
        maxZoom: 14,
        animate: true
      });
    }
    const timing = Number.isFinite(totalServerMs) ? ` · ${totalServerMs.toFixed(1)} ms` : '';
    if (multiRouteCandidates.length < 4) {
      setText('routeHint', `多路径已完成 · ${multiRouteCandidates.length} 条候选，正在补足`);
      setStatus(`多路径完成 · ${runId} · ${multiRouteCandidates.length} 条，补足中`, 'ready');
      fillMultiRouteAlternatives(runId, [...multiRouteCandidates], controller, requestPayload, totalServerMs);
    } else {
      setText('routeHint', `多路径已完成 · ${multiRouteCandidates.length} 条候选路线`);
      setStatus(`多路径完成 · ${runId}${timing}`, 'ready');
    }
    if ($('callExternalRoutes')?.checked && startCoords && endCoords) queryExternalRoutes();
  } catch (error) {
    if (activeMultiRouteRunId !== runId || error?.code === 'ABORTED') return;
    renderMultiRouteError(runId, error);
    setStatus(`多路径失败 · ${runId} · ${error.message}`, 'error');
  } finally {
    if (activeMultiRouteRunId === runId) {
      multiRouteAbortController = null;
      if (button) button.disabled = false;
    }
  }
}

function queryExternalRoutes() {
  if (!startCoords || !endCoords || busy) return;
  const runId = ++externalRouteRunId;
  clearExternalRouteResult();
  renderExternalRoutePending(runId);
  requestExternalRoutes(runId)
    .then((payload) => renderExternalRouteResult(runId, payload))
    .catch((error) => renderExternalRouteResult(runId, null, error));
}

function clearExternalRouteResult() {
  lastExternalRouteResult = null;
  externalRouteResults = [];
  selectedExternalProviders.clear();
  layers.externalRoute.clearLayers();
  const section = $('externalRouteSection');
  if (section) section.hidden = true;
  setText('externalRouteStatus', '未调用');
  setText('externalRouteSummary', '');
  renderMultiRouteMapLegend();
}

function renderExternalRoutePending(runId) {
  const section = $('externalRouteSection');
  const summary = $('externalRouteSummary');
  if (!section || !summary) return;
  section.hidden = false;
  setText('externalRouteStatus', '查询中');
  summary.innerHTML = `<div class="external-route-row"><div class="external-route-content"><strong>外部路线</strong><small>${escapeHtml(runId)} · 正在请求 OSRM / Valhalla</small></div></div>`;
}

const EXTERNAL_ROUTE_COLORS = { osrm: '#e05a7a', valhalla: '#2f9e8f' };

function externalRouteCoordinates(item) {
  const coordinates = item?.geometry?.type === 'LineString' ? item.geometry.coordinates : [];
  return (Array.isArray(coordinates) ? coordinates : [])
    .map((coordinate) => [Number(coordinate?.[1]), Number(coordinate?.[0])])
    .filter(([lat, lon]) => Number.isFinite(lat) && Number.isFinite(lon));
}

function renderExternalRouteMap() {
  layers.externalRoute.clearLayers();
  externalRouteResults.forEach((item) => {
    if (item?.status !== 'ok' || !selectedExternalProviders.has(item.provider)) return;
    const coordinates = externalRouteCoordinates(item);
    if (coordinates.length < 2) return;
    const color = EXTERNAL_ROUTE_COLORS[item.provider] || '#6f789e';
    L.polyline(coordinates, {
      color,
      weight: 8,
      opacity: .82,
      lineCap: 'round',
      lineJoin: 'round',
      className: 'external-route-line',
      interactive: false
    }).addTo(layers.externalRoute);
    L.polyline(coordinates, {
      color: '#fff9e8',
      weight: 3,
      opacity: .92,
      dashArray: '9 11',
      lineCap: 'round',
      lineJoin: 'round',
      className: 'external-route-flow',
      interactive: false
    }).addTo(layers.externalRoute);
  });
}

function toggleExternalRouteProvider(provider, visible) {
  if (visible) selectedExternalProviders.add(provider);
  else selectedExternalProviders.delete(provider);
  renderExternalRouteMap();
  renderMultiRouteMapLegend();
}

function renderExternalRouteSummary() {
  const summary = $('externalRouteSummary');
  if (!summary) return;
  summary.innerHTML = externalRouteResults.length ? externalRouteResults.map((item) => {
    const provider = item.provider === 'osrm' ? 'OSRM' : item.provider === 'valhalla' ? 'Valhalla' : (item.provider || '外部服务');
    const status = item.status === 'ok' ? '成功' : item.status === 'timeout' ? '超时' : item.status === 'no_route' ? '无路线' : '服务错误';
    const detail = item.status === 'ok'
      ? `${(Number(item.distance_m || 0) / 1000).toFixed(2)} km · ${Math.round(Number(item.duration_s || 0) / 60)} min`
      : (item.error || status);
    const canDisplay = item.status === 'ok' && externalRouteCoordinates(item).length > 1;
    const checked = selectedExternalProviders.has(item.provider);
    return `<div class="external-route-row${item.status === 'ok' ? '' : ' is-failed'}">
      <div class="external-route-content"><strong>${escapeHtml(provider)}</strong><small>${escapeHtml(status)} · ${escapeHtml(detail)}</small></div>
      ${canDisplay ? `<label class="external-route-toggle"><input type="checkbox" data-external-provider="${escapeHtml(item.provider)}"${checked ? ' checked' : ''}><span>显示地图</span></label>` : ''}
    </div>`;
  }).join('') : '<div class="external-route-row is-failed"><strong>外部路线</strong><small>没有返回可用结果</small></div>';
}

function renderExternalRouteResult(runId, payload, error = null) {
  if (runId !== externalRouteRunId || !$('callExternalRoutes')?.checked) return;
  const section = $('externalRouteSection');
  const summary = $('externalRouteSummary');
  if (!section || !summary) return;
  section.hidden = false;
  if (error) {
    lastExternalRouteResult = { runId, error: error.message || String(error), results: [] };
    externalRouteResults = [];
    selectedExternalProviders.clear();
    layers.externalRoute.clearLayers();
    setText('externalRouteStatus', '查询失败');
    summary.innerHTML = `<div class="external-route-row is-failed"><strong>外部路线</strong><small>${escapeHtml(error.message || '服务不可用')}</small></div>`;
    return;
  }
  const results = Array.isArray(payload?.results) ? payload.results : [];
  lastExternalRouteResult = { runId, ...payload, results };
  externalRouteResults = results;
  selectedExternalProviders.clear();
  layers.externalRoute.clearLayers();
  const successful = results.filter((item) => item?.status === 'ok').length;
  results.forEach((item) => {
    if (item?.status === 'ok' && externalRouteCoordinates(item).length > 1) {
      selectedExternalProviders.add(item.provider);
    }
  });
  setText('externalRouteStatus', `${successful}/${results.length} 个服务成功 · 已自动显示`);
  renderExternalRouteSummary();
  renderExternalRouteMap();
  renderMultiRouteMapLegend();
}

async function requestExternalRoutes(runId) {
  const response = await fetch(EXTERNAL_ROUTE_URL, {
    method: 'POST',
    headers: { Accept: 'application/json', 'Content-Type': 'application/json' },
    body: JSON.stringify({
      run_id: runId,
      start: { lon: startCoords[1], lat: startCoords[0] },
      end: { lon: endCoords[1], lat: endCoords[0] },
      providers: ['osrm', 'valhalla']
    })
  });
  const payload = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(payload.error || `外部路线服务 HTTP ${response.status}`);
  return payload;
}

function selectRouteFromSettings() {
  clearMultiRouteResult();
  activeRoute = [];
  activeRouteEdges = [];
  activeRouteEnergy = null;
  layers.search.clearLayers();
  layers.searchFrontier.clearLayers();
  draw();
  updateMetrics(false);
  syncTrafficControls();
  setText('routeHint', '导航设置已更新，请重新规划');
}

function setStatus(message, type = '') {
  setText('mapStatus', message);
  const note = $('systemNote');
  if (note) {
    note.innerHTML = `<span class="note-mark">i</span><span>${escapeHtml(message)}</span>`;
  }
}

function routeExportCoordinates() {
  const coordinates = [];
  const append = (position) => {
    const coordinate = edgeCoordinate(position);
    if (!coordinate) return;
    const last = coordinates[coordinates.length - 1];
    if (last && last[0] === coordinate[0] && last[1] === coordinate[1]) return;
    coordinates.push(coordinate);
  };
  (Array.isArray(activeRouteEdges) ? activeRouteEdges : []).forEach((edge) => {
    (Array.isArray(edge.geometry) ? edge.geometry : []).forEach(append);
  });
  if (coordinates.length < 2) {
    latLngs(activeRoute).filter(Boolean).forEach(append);
  }
  return coordinates;
}

function routeExportMeta() {
  const distance = routeDistance(activeRoute);
  const times = (activeRouteEdges || [])
    .map((edge) => edgeEstimatedSeconds(edge))
    .filter(Number.isFinite);
  const duration = times.length ? times.reduce((sum, value) => sum + value, 0) : distance / (60 / 3.6);
  const candidate = multiRouteCandidates[selectedMultiRouteIndex];
  const candidateEnergy = Number(candidate?.estimated_energy_kwh);
  const edgeEnergy = (activeRouteEdges || [])
    .map((edge) => Number(edge.estimated_energy_kwh))
    .filter(Number.isFinite);
  const energy = Number.isFinite(candidateEnergy)
    ? candidateEnergy
    : (edgeEnergy.length ? edgeEnergy.reduce((sum, value) => sum + value, 0) : null);
  return {
    name: `G4 ${$('strategyLabel')?.textContent || '路线'}`,
    strategy: $('strategyLabel')?.textContent || '',
    algorithm: $('algorithm')?.value || 'A*',
    routeMode: $('routeMode')?.value || '',
    distanceM: distance,
    durationS: duration,
    energyKwh: energy,
    start: startCoords ? { lat: Number(startCoords[0]), lon: Number(startCoords[1]) } : null,
    end: endCoords ? { lat: Number(endCoords[0]), lon: Number(endCoords[1]) } : null,
    startKey,
    endKey,
    candidateId: candidate?.id || null,
    pointCount: activeRoute.length,
    edgeCount: activeRouteEdges.length
  };
}

function buildRouteGeoJson() {
  const meta = routeExportMeta();
  const coordinates = routeExportCoordinates()
    .map(([lat, lon]) => [Number(lon.toFixed(6)), Number(lat.toFixed(6))]);
  const features = [{
    type: 'Feature',
    properties: {
      name: meta.name,
      strategy: meta.strategy,
      algorithm: meta.algorithm,
      route_mode: meta.routeMode,
      distance_m: Math.round(meta.distanceM * 10) / 10,
      duration_s: Math.round(meta.durationS * 10) / 10,
      energy_kwh: meta.energyKwh == null ? null : Math.round(meta.energyKwh * 1000) / 1000,
      start_node: meta.startKey,
      end_node: meta.endKey,
      candidate_id: meta.candidateId,
      point_count: meta.pointCount,
      edge_count: meta.edgeCount,
      generated_at: new Date().toISOString()
    },
    geometry: { type: 'LineString', coordinates }
  }];
  if (meta.start) {
    features.push({
      type: 'Feature',
      properties: { role: 'start' },
      geometry: { type: 'Point', coordinates: [meta.start.lon, meta.start.lat] }
    });
  }
  if (meta.end) {
    features.push({
      type: 'Feature',
      properties: { role: 'end' },
      geometry: { type: 'Point', coordinates: [meta.end.lon, meta.end.lat] }
    });
  }
  return { type: 'FeatureCollection', features };
}

function escapeXml(value) {
  return String(value).replace(/[&<>'"]/g, (character) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', "'": '&apos;', '"': '&quot;'
  })[character]);
}

function buildRouteGpx() {
  const meta = routeExportMeta();
  const coordinates = routeExportCoordinates();
  const description = `${meta.strategy} · ${(meta.distanceM / 1000).toFixed(2)} km · ${Math.round(meta.durationS / 60)} min`;
  const points = coordinates.map(([lat, lon]) =>
    `      <trkpt lat="${lat.toFixed(6)}" lon="${lon.toFixed(6)}"></trkpt>`).join('\n');
  return `<?xml version="1.0" encoding="UTF-8"?>
<gpx version="1.1" creator="G4 Vehicle Navigation" xmlns="http://www.topografix.com/GPX/1/1">
  <metadata>
    <name>${escapeXml(meta.name)}</name>
    <desc>${escapeXml(description)}</desc>
    <time>${new Date().toISOString()}</time>
  </metadata>
  <trk>
    <name>${escapeXml(meta.name)}</name>
    <desc>${escapeXml(description)}</desc>
    <trkseg>
${points}
    </trkseg>
  </trk>
</gpx>`;
}

function downloadTextFile(filename, mime, text) {
  const blob = new Blob([text], { type: `${mime};charset=utf-8` });
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement('a');
  anchor.href = url;
  anchor.download = filename;
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 1500);
}

function routeFileStamp() {
  const date = new Date();
  const pad = (value) => String(value).padStart(2, '0');
  return `${date.getFullYear()}${pad(date.getMonth() + 1)}${pad(date.getDate())}-${pad(date.getHours())}${pad(date.getMinutes())}`;
}

function exportRoute(format) {
  if (activeRoute.length < 2) {
    setStatus('当前没有可导出的路线', 'ready');
    return;
  }
  const stamp = routeFileStamp();
  if (format === 'gpx') {
    downloadTextFile(`G4-route-${stamp}.gpx`, 'application/gpx+xml', buildRouteGpx());
    setStatus('已导出 GPX 文件', 'ready');
  } else {
    downloadTextFile(`G4-route-${stamp}.geojson`, 'application/geo+json', JSON.stringify(buildRouteGeoJson(), null, 2));
    setStatus('已导出 GeoJSON 文件', 'ready');
  }
}

function encodeBase64Url(text) {
  const bytes = new TextEncoder().encode(text);
  let binary = '';
  bytes.forEach((byte) => { binary += String.fromCharCode(byte); });
  return btoa(binary).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
}

function decodeBase64Url(value) {
  const padded = value.replace(/-/g, '+').replace(/_/g, '/');
  const binary = atob(padded + '='.repeat((4 - (padded.length % 4)) % 4));
  const bytes = Uint8Array.from(binary, (character) => character.charCodeAt(0));
  return new TextDecoder().decode(bytes);
}

function buildShareState() {
  const candidate = multiRouteCandidates[selectedMultiRouteIndex];
  const isMulti = activeRouteSource === 'multi' && Boolean(candidate);
  return {
    v: 1,
    source: isMulti ? 'multi' : 'single',
    candidate: isMulti ? candidate.id : null,
    start: startCoords ? { lat: Number(startCoords[0]), lon: Number(startCoords[1]) } : null,
    end: endCoords ? { lat: Number(endCoords[0]), lon: Number(endCoords[1]) } : null,
    algorithm: $('algorithm')?.value || 'A*',
    mode: $('routeMode')?.value || '最快'
  };
}

function buildShareUrl() {
  const base = `${location.origin}${location.pathname}${location.search}`;
  return `${base}#route=${encodeBase64Url(JSON.stringify(buildShareState()))}`;
}

async function copyTextToClipboard(text) {
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch (error) { /* fallback below */ }
  try {
    const area = document.createElement('textarea');
    area.value = text;
    area.setAttribute('readonly', '');
    area.style.position = 'fixed';
    area.style.opacity = '0';
    document.body.appendChild(area);
    area.select();
    const copied = document.execCommand('copy');
    area.remove();
    return copied;
  } catch (error) {
    return false;
  }
}

async function shareRoute() {
  if (activeRoute.length < 2) {
    setStatus('当前没有可分享的路线', 'ready');
    return;
  }
  const url = buildShareUrl();
  const copied = await copyTextToClipboard(url);
  if (copied) setStatus('分享链接已复制到剪贴板', 'ready');
  else window.prompt('复制分享链接', url);
}

function readSharedRoute() {
  const match = location.hash.match(/^#route=(.+)$/);
  if (!match) return null;
  try {
    const state = JSON.parse(decodeBase64Url(match[1]));
    if (!state || state.v !== 1 || !state.start || !state.end) return null;
    const values = [state.start.lat, state.start.lon, state.end.lat, state.end.lon].map(Number);
    if (!values.every(Number.isFinite)) return null;
    return state;
  } catch (error) {
    return null;
  }
}

async function waitForBackendReady(timeout = 120000) {
  const deadline = Date.now() + timeout;
  let lastRetry = 0;
  while (Date.now() < deadline) {
    try {
      const response = await fetch('/api/health', { cache: 'no-store' });
      if (response.ok) {
        const payload = await response.json();
        if (payload.ready) return true;
      }
    } catch (error) { /* retry */ }
    if (Date.now() - lastRetry > 8000) {
      lastRetry = Date.now();
      fetch('/api/startup/retry', { method: 'POST' }).catch(() => {});
    }
    await delay(1000);
  }
  return false;
}

async function restoreSharedRoute(state) {
  if (!state) return;
  setStatus('正在打开分享路线…', 'live');
  const ready = await waitForBackendReady(120000);
  if (!ready) {
    setStatus('路网仍在加载，分享路线暂未恢复', 'ready');
    return;
  }
  startCoords = [Number(state.start.lat), Number(state.start.lon)];
  endCoords = [Number(state.end.lat), Number(state.end.lon)];
  startKey = null;
  endKey = null;
  setFieldValue('startNode', '分享起点 · 待吸附');
  setFieldValue('endNode', '分享终点 · 待吸附');
  updateNavStopSummary();
  if (state.algorithm && Array.from($('algorithm').options).some((option) => option.value === state.algorithm)) {
    $('algorithm').value = state.algorithm;
  }
  if (state.mode && Array.from($('routeMode').options).some((option) => option.value === state.mode)) {
    $('routeMode').value = state.mode;
  }
  setNavigationPanelOpen(false);
  if (state.source === 'multi') {
    await runMultiRoute();
    const index = multiRouteCandidates.findIndex((candidate) => String(candidate.id) === String(state.candidate));
    const chosen = index >= 0 ? index : 0;
    if (multiRouteCandidates[chosen]) {
      selectMultiRouteCandidate(chosen);
      applyCandidateRoute(multiRouteCandidates[chosen], chosen);
    }
  } else {
    const animation = Boolean($('searchAnimation')?.checked);
    if ($('searchAnimation')) $('searchAnimation').checked = false;
    await runPlan();
    if ($('searchAnimation')) $('searchAnimation').checked = animation;
  }
  setStatus('已打开分享路线', 'ready');
}

function applySkin(skin, announce = true) {
  const nextSkin = skinDefinitions[skin] ? skin : 'rose';
  document.body.classList.remove('skin-rose', 'skin-sage', 'skin-lavender', 'skin-coast');
  document.body.classList.add(`skin-${nextSkin}`);
  $('skinSelect').value = nextSkin;
  try { window.localStorage.setItem('g4-navigation-skin', nextSkin); } catch (error) { /* storage may be disabled */ }
  if (announce) setStatus(`已切换配色 · ${skinDefinitions[nextSkin].label}`, 'ready');
}

function markRouteFailure(message) {
  setText('resultBadge', activeRoute.length > 1 ? '规划失败' : '待规划');
  setText('routeHint', message || '规划失败，请重试');
  setText('progressValue', '0%');
  const bar = $('routeProgress');
  if (bar) bar.style.width = '0%';
}

function fitRouteToMap() {
  if (activeRoute.length < 2) return;
  const points = latLngs(activeRoute).filter(Boolean);
  if (points.length < 2) return;
  map.fitBounds(L.latLngBounds(points), {
    paddingTopLeft: [75, 75],
    paddingBottomRight: [75, 260],
    maxZoom: 15,
    animate: true
  });
}

function updateMetrics(done = true) {
  const distance = routeDistance(activeRoute);  const segmentDistances = routeSegmentDistances(activeRoute);
  const expandedRaw = lastSearchStats.expanded;
  const expanded = expandedRaw == null ? NaN : Number(expandedRaw);
  setText('distanceMetric', (distance / 1000).toFixed(2));
  const estimatedMinutes = activeRoute.length > 1 ? Math.max(1, Math.round(routeEstimatedTimeSeconds() / 60)) : null;
  setText('estimatedTimeMetric', estimatedMinutes == null ? '—' : estimatedMinutes);
  setText('expandedMetric', done && Number.isFinite(expanded) ? expanded.toLocaleString() : '—');
  setText('queryMetric', done ? (lastSearchStats.elapsed ? lastSearchStats.elapsed.toFixed(1) : '—') : '—');
  setText('strategyLabel', `${$('algorithm').value} · ${$('routeMode').value}`);
  setText('segmentCount', `${Math.max(0, activeRoute.length - 1)} 段`);
  const segmentTotal = Math.max(0, activeRoute.length - 1);
  const segmentLimit = 80;
  const segmentNodes = activeRoute.slice(0, segmentLimit + 1);
  const segmentHtml = segmentNodes.slice(0, -1).map((id, i) => `<li>${escapeHtml(routeSegmentLabel(id, activeRoute[i + 1], activeRouteEdges[i]))} <span style="margin-left:auto;color:#9aa8a8">${Math.round(segmentDistances[i])} m</span></li>`).join('');
  const segmentMore = segmentTotal > segmentLimit ? `<li class="segment-more">… 其余 ${segmentTotal - segmentLimit} 段已省略</li>` : '';
  $('segmentList').innerHTML = segmentHtml + segmentMore;
  renderEnergySummary(activeRouteEnergy);
  populateCustomEventEdges();
  renderCustomTrafficEvents();
  syncDriveStatusbar();
}

function renderRouteComparison(item = activeRouteHistoryItem) {
  const section = $('comparisonSection');
  const list = $('comparisonList');
  if (!section || !list) return;
  const runs = Array.isArray(item?.comparisons) ? item.comparisons : [];
  section.hidden = runs.length === 0;
  setText('comparisonCount', `${runs.length} 次`);
  if (!runs.length) {
    list.innerHTML = '';
    return;
  }
  const elapsedValues = runs.map((run) => Number(run.elapsed)).filter(Number.isFinite);
  const expandedValues = runs.map((run) => (run.expanded == null ? NaN : Number(run.expanded))).filter(Number.isFinite);
  const bestElapsed = elapsedValues.length ? Math.min(...elapsedValues) : Infinity;
  const bestExpanded = expandedValues.length ? Math.min(...expandedValues) : Infinity;
  list.innerHTML = runs.map((run, index) => {
    const elapsed = Number(run.elapsed);
    const expanded = run.expanded == null ? NaN : Number(run.expanded);
    const badges = [
      elapsed === bestElapsed ? '最快' : '',
      expanded === bestExpanded ? '少扩展' : ''
    ].filter(Boolean).join(' · ');
    return `
      <div class="comparison-row${badges ? ' is-best' : ''}">
        <span class="comparison-run-index">${String(index + 1).padStart(2, '0')}</span>
        <div class="comparison-run-main">
          <strong>${escapeHtml(run.algorithm || '未知算法')}</strong>
          <small>${escapeHtml(run.mode || '默认目标')} · ${Number(run.distanceKm || 0).toFixed(2)} km${badges ? ` · ${badges}` : ''}</small>
        </div>
        <div class="comparison-run-metrics">
          <span><b>${Number.isFinite(expanded) ? expanded.toLocaleString() : '—'}</b><small>nodes</small></span>
          <span><b>${Number.isFinite(elapsed) ? elapsed.toFixed(1) : '—'}</b><small>ms</small></span>
        </div>
      </div>`;
  }).join('');
  setText('comparisonHint', runs.length < 2 ? '再次规划同一起终点，可对比不同算法的搜索表现。' : '数值越小表示本次搜索开销越低。');
}

function renderRouteHistory() {
  const anchor = $('routeHistoryAnchor');
  const list = $('routeHistoryList');
  if (!anchor || !list) return;
  const shouldShow = routeHistory.length > 0 && (!navigationPanelOpen || routeSummaryCollapsed);
  anchor.hidden = !shouldShow;
  setText('routeHistoryCount', String(routeHistory.length));
  list.innerHTML = routeHistory.map((item, index) => `
    <button class="route-history-item" type="button" data-history-index="${index}">
      <span class="route-history-index">${String(item.sequence || index + 1).padStart(2, '0')}</span>
      <span class="route-history-pair"><span>${escapeHtml(item.startLabel)}</span><b>→</b><span>${escapeHtml(item.endLabel)}</span></span>
      <small>${item.distanceKm.toFixed(2)} km · 点击查看路线设置</small>
    </button>
  `).join('');
}

function setPlanKicker(sequence = 1) {
  setText('planKicker', `${String(sequence).padStart(2, '0')} / PLAN`);
}

function setRouteSummaryCollapsed(collapsed) {
  routeSummaryCollapsed = collapsed;
  document.querySelector('.workspace')?.classList.toggle('route-summary-collapsed', collapsed);
  if (collapsed) closeDock();
  else if (activeRoute.length > 1) openDock('summary');
  if (collapsed && $('routeHistoryDetails')) $('routeHistoryDetails').open = false;
  renderRouteHistory();
  window.setTimeout(refreshMapSize, 180);
}

function rememberRouteHistory(overrides = {}) {
  if (!startKey || !endKey || activeRoute.length < 2) return;
  const existingIndex = routeHistory.findIndex((item) => item.startKey === startKey && item.endKey === endKey);
  const previousItem = existingIndex >= 0 ? routeHistory[existingIndex] : null;
  const sequence = ++routeSequence;
  const run = {
    sequence,
    algorithm: overrides.algorithm || $('algorithm').value,
    mode: overrides.mode || $('routeMode').value,
    path: [...activeRoute],
    edgePath: activeRouteEdges.map((edge) => ({ ...edge })),
    expanded: lastSearchStats.expanded,
    elapsed: lastSearchStats.elapsed,
    distanceKm: routeDistance(activeRoute) / 1000
  };
  const item = {
    startKey,
    endKey,
    startLabel: nodeLabel(startKey),
    endLabel: nodeLabel(endKey),
    ...run,
    comparisons: [...(previousItem?.comparisons || []), run].slice(-12)
  };
  if (existingIndex >= 0) routeHistory.splice(existingIndex, 1);
  routeHistory.unshift(item);
  routeHistory = routeHistory.slice(0, ROUTE_HISTORY_LIMIT);
  activeRouteHistoryItem = item;
  setPlanKicker(sequence);
  renderRouteComparison(item);
  renderRouteHistory();
}

function restoreRouteHistory(index) {
  const item = routeHistory[index];
  if (!item || !item.path.every((key) => point(key))) {
    setStatus('历史路线所需的路网区域尚未加载，请先回到对应地图区域');
    return;
  }
  startKey = item.startKey;
  endKey = item.endKey;
  clickSelectStart = false;
  activeRouteHistoryItem = item;
  setPlanKicker(item.sequence || index + 1);
  activeRoute = [...item.path];
  activeRouteSource = 'single';
  activeRouteEdges = item.edgePath.map((edge) => ({ ...edge }));
  lastSearchStats = { expanded: item.expanded, elapsed: item.elapsed };
  if ($('algorithm')) $('algorithm').value = item.algorithm;
  if ($('routeMode')) $('routeMode').value = item.mode;
  setFieldValue('startNode', `${formatNodeId(startKey)} · 已吸附道路节点`);
  setFieldValue('endNode', `${formatNodeId(endKey)} · 已吸附道路节点`);
  updateNavStopSummary();
  renderRouteComparison(item);
  $('routeHistoryDetails').open = false;
  setNavigationPanelOpen(true);
  document.querySelector('.workspace')?.classList.add('route-planned');
  setRouteSummaryCollapsed(false);
  draw();
  updateMetrics(true);
  setStatus('已打开历史路线', 'ready');
}

function cancelAnimations() {
  animationToken += 1;
  busy = false;
  driveState = null;
  vehicleLastPosition = null;
  vehicleLastEdgeIndex = 0;
  if (vehicleMarker) {
    layers.vehicle.clearLayers();
    vehicleMarker = null;
  }
  const controls = $('driveControls');
  if (controls) controls.hidden = true;
  const pause = $('drivePauseBtn');
  if (pause) pause.textContent = '暂停';
}
function syncChReplayButton() {
  const button = $('contractionBtn');
  if (button) button.hidden = $('algorithm')?.value !== 'CH';
}
function setButtons(disabled) {
  ['planBtn', 'contractionBtn', 'multiRouteBtn', 'trafficBtn', 'trafficScenarioBtn', 'regionBtn', 'algorithm', 'routeMode', 'avoidHighway', 'avoidTraffic', 'avoidToll', 'hardAvoidTraffic', 'requireCharging', 'useObservedSpeed', 'vehicleRange', 'reserveRange', 'callExternalRoutes', 'preferScenic', 'preferCharging', 'searchAnimation']
    .forEach((id) => { const control = $(id); if (control) control.disabled = disabled; });
  syncTrafficControls();
}

function renderSearchSnapshot(snapshot, displayState) {
  layers.search.clearLayers();
  layers.searchFrontier.clearLayers();
  const visibleExpanded = [...displayState.expanded].slice(-650);
  const visibleFrontier = snapshot.frontier.slice(0, 240);
  visibleExpanded.forEach((key) => {
    L.marker(point(key), { icon: L.divIcon({ className: 'search-point', iconSize: [9, 9], iconAnchor: [4.5, 4.5] }), interactive: false }).addTo(layers.search);
  });
  visibleFrontier.forEach((key) => {
    L.marker(point(key), { icon: L.divIcon({ className: 'frontier-node', html: '<span></span>', iconSize: [18, 18], iconAnchor: [9, 9] }), interactive: false }).addTo(layers.searchFrontier);
  });
  if (snapshot.current) {
    L.marker(point(snapshot.current), { icon: L.divIcon({ className: 'frontier-current', html: '<span>◆</span>', iconSize: [18, 18], iconAnchor: [9, 9] }), interactive: false }).addTo(layers.searchFrontier);
  }
  setText('routeHint', `已遍历 ${displayState.expandedTotal} 个折点 · 边界 ${snapshot.frontierCount ?? snapshot.frontier.length} 个折点`);
}

async function replay() {
  if (!startCoords || !endCoords) {
    setText('resultBadge', '待规划');
    setText('routeHint', '请先设置起点和终点');
    setStatus('请先在地图上点击道路设置起点和终点');
    return;
  }
  cancelAnimations(); busy = true; setButtons(true); setStatus('正在展开搜索边界…', 'live');
  setText('resultBadge', '规划中');
  const runId = ++externalRouteRunId;
  clearExternalRouteResult();
  const externalPromise = $('callExternalRoutes')?.checked
    ? (renderExternalRoutePending(runId), requestExternalRoutes(runId))
        .then((payload) => renderExternalRouteResult(runId, payload))
        .catch((error) => renderExternalRouteResult(runId, null, error))
    : null;
  let plan;
  try {
    const payload = await requestBackendRoute();
    plan = { path: payload.path || [], edgePath: payload.edges || [], snapshots: payload.snapshots || [], expanded: payload.expanded || 0, queuePushes: payload.queuePushes || 0 };
    plan.serverMs = payload.server_ms;
  } catch (error) {
    busy = false; setButtons(false); markRouteFailure(`后端路径规划失败 · ${error.message}`); setStatus(`后端路径规划失败 · ${error.message}`, 'error');
    return;
  }
  // Do not wait for OSRM/Valhalla: the local G4 result and animation stay responsive.
  void externalPromise;
  const searchElapsed = Number.isFinite(plan.serverMs) ? plan.serverMs : 0;
  const token = animationToken;
  if (!plan.path.length) {
    busy = false; setButtons(false); setText('resultBadge', '无路线'); setText('routeHint', '当前约束下没有找到可行路径，请检查偏好或封路设置'); setStatus('当前约束下没有找到可行路径', 'ready');
    return;
  }
  if (!$('searchAnimation')?.checked) {
    layers.search.clearLayers(); layers.searchFrontier.clearLayers();
    activeRoute = plan.path;
    activeRouteSource = 'single';
    activeRouteEdges = plan.edgePath || [];
    lastSearchStats = { expanded: plan.expanded, queuePushes: plan.queuePushes, elapsed: searchElapsed };
    $('routeProgress').style.width = '0%';
    setText('progressValue', '0%');
    document.querySelector('.workspace')?.classList.add('route-planned');
    rememberRouteHistory();
    setRouteSummaryCollapsed(false);
    busy = false; setButtons(false);
    draw(); updateMetrics(true); setText('resultBadge', '已规划'); fitRouteToMap();
    setStatus(`规划完成 · 已扩展 ${plan.expanded} 个道路节点`, 'ready');
    return;
  }
  const snapshotStep = Math.max(1, Math.ceil(plan.snapshots.length / 42));
  const frameDelay = plan.snapshots.length > 1800 ? 42 : 58;
  const displayState = { expanded: new Set(), expandedTotal: 0 };
  let frameIndex = 0;
  for (let index = 0; index < plan.snapshots.length; index += 1) {
    if (token !== animationToken) return;
    const snapshot = plan.snapshots[index];
    snapshot.expandedDelta?.forEach((key) => displayState.expanded.add(key));
    displayState.expandedTotal += snapshot.expandedDelta?.length || 0;
    if (displayState.expanded.size > 900) displayState.expanded = new Set([...displayState.expanded].slice(-900));
    if (index % snapshotStep !== 0 && index !== plan.snapshots.length - 1) continue;
    renderSearchSnapshot(snapshot, displayState);
    frameIndex += 1;
    const totalFrames = Math.ceil(plan.snapshots.length / snapshotStep);
    const progress = Math.round(frameIndex / totalFrames * 100);
    setText('progressValue', `${progress}%`);
    $('routeProgress').style.width = `${progress}%`;
    await delay(frameDelay);
  }
  if (token !== animationToken) return;
  await delay(220);
  layers.search.clearLayers(); layers.searchFrontier.clearLayers();
  activeRoute = plan.path;
  activeRouteEdges = plan.edgePath || [];
  lastSearchStats = { expanded: plan.expanded, queuePushes: plan.queuePushes, elapsed: searchElapsed };
  document.querySelector('.workspace')?.classList.add('route-planned');
  rememberRouteHistory();
  setRouteSummaryCollapsed(false);
  busy = false; setButtons(false);
  draw(); updateMetrics(true); setText('resultBadge', '已规划'); fitRouteToMap(); setStatus(`规划完成 · 已扩展 ${plan.expanded} 个道路节点`, 'ready');
}

async function runPlan() {
  clearMultiRouteResult();
  cancelAnimations(); layers.search.clearLayers(); layers.searchFrontier.clearLayers(); activeRoute = []; activeRouteEdges = []; activeRouteEnergy = null; draw(); updateMetrics(false); setText('routeHint', `${$('algorithm').value} 搜索中，正在展开候选节点`); setText('progressValue', '0%'); $('routeProgress').style.width = '0%';
  syncTrafficControls();
  await replay();
  if (!busy && activeRoute.length) setText('routeHint', `${$('algorithm').value} 搜索轨迹已完成`);
}

async function contractions() {
  const bar = $('chMapReplayBar');
  if (!window.G4ChApi || !window.G4ChReplay || !window.G4ChMapReplay) {
    setStatus('CH 预处理回放组件不可用', 'error');
    return;
  }
  $('analysisPanel').hidden = true;
  setStatus('正在加载 CH 预处理事件…', 'live');
  try {
    const replay = await window.G4ChApi.getEvents('guangdong');
    window.G4ChMapReplay.clear();
    window.G4ChReplay.mount(replay.events || [], replay);
    window.G4ChReplay.setMeta(replay);
    window.G4ChMapReplay.toggle();
    if (bar) bar.hidden = false;
    window.G4ChReplay.play();
    setStatus('CH 预处理动画已在主地图播放 · 广东省路网', 'live');
  } catch (error) {
    if (bar) bar.hidden = true;
    setStatus('CH 预处理加载失败 · ' + error.message, 'error');
  }
}

function edgeCoordinate(position) {
  const lat = Number(position?.lat ?? position?.[0]);
  const lon = Number(position?.lon ?? position?.[1]);
  return Number.isFinite(lat) && Number.isFinite(lon) ? [lat, lon] : null;
}

function buildDrivePath() {
  const points = [];
  const edgeStarts = [];
  const edges = Array.isArray(activeRouteEdges) ? activeRouteEdges : [];
  let distance = 0;
  edges.forEach((edge, index) => {
    edgeStarts[index] = distance;
    (Array.isArray(edge.geometry) ? edge.geometry : []).forEach((position) => {
      const coordinate = edgeCoordinate(position);
      if (!coordinate) return;
      const last = points[points.length - 1];
      if (last && last[0] === coordinate[0] && last[1] === coordinate[1]) return;
      if (last) distance += geographicDistance(last, coordinate);
      points.push(coordinate);
    });
  });
  if (points.length < 2) {
    points.length = 0;
    edgeStarts.length = 0;
    distance = 0;
    latLngs(activeRoute).filter(Boolean).forEach((coordinate) => {
      const last = points[points.length - 1];
      if (last) distance += geographicDistance(last, coordinate);
      points.push(coordinate);
    });
  }
  const cumulative = [0];
  for (let index = 1; index < points.length; index += 1) {
    cumulative[index] = cumulative[index - 1] + geographicDistance(points[index - 1], points[index]);
  }
  const totalDistance = Math.max(1, cumulative[cumulative.length - 1] || routeDistance(activeRoute));
  const edgeTimes = edges.map((edge) => edgeEstimatedSeconds(edge)).filter(Number.isFinite);
  const totalTime = edgeTimes.reduce((sum, value) => sum + value, 0);
  const duration = Math.min(30, Math.max(6, totalTime > 0 ? (totalTime / 60) * 1.2 : (totalDistance / 1000) * 0.18));
  return { points, cumulative, totalDistance, duration, edgeStarts };
}

function positionAtDistance(state, distance) {
  const { points, cumulative } = state;
  let low = 0;
  let high = cumulative.length - 1;
  while (low < high) {
    const mid = (low + high) >> 1;
    if (cumulative[mid] < distance) low = mid + 1;
    else high = mid;
  }
  const index = Math.max(1, low);
  const start = cumulative[index - 1];
  const end = cumulative[index];
  const span = end - start || 1;
  const ratio = Math.min(1, Math.max(0, (distance - start) / span));
  const a = points[index - 1];
  const b = points[index];
  return [a[0] + (b[0] - a[0]) * ratio, a[1] + (b[1] - a[1]) * ratio];
}

function edgeIndexAtDistance(state, distance) {
  if (!state.edgeStarts.length) return 0;
  let index = state.edgeStarts.length - 1;
  for (let cursor = 1; cursor < state.edgeStarts.length; cursor += 1) {
    if (distance < state.edgeStarts[cursor]) {
      index = cursor - 1;
      break;
    }
  }
  return Math.max(0, index);
}

function showDriveControls() {
  const bar = $('driveStatusbar');
  if (bar) bar.hidden = false;
  document.querySelector('.map-stage')?.classList.add('has-drive-status');
  const pause = $('drivePauseBtn');
  if (pause) {
    pause.hidden = false;
    pause.disabled = false;
    pause.textContent = '暂停';
  }
  const speed = $('driveSpeed');
  if (speed) {
    speed.disabled = false;
    const speedLabel = speed.closest('.drive-status-speed');
    if (speedLabel) speedLabel.hidden = false;
  }
  setText('driveStatusStrategy', $('strategyLabel')?.textContent || '当前路线');
}

function toggleDrivePause() {
  if (!driveState) return;
  driveState.paused = !driveState.paused;
  driveState.lastAt = performance.now();
  const pause = $('drivePauseBtn');
  if (pause) pause.textContent = driveState.paused ? '继续' : '暂停';
  setText('resultBadge', driveState.paused ? '已暂停' : '行驶中');
  const remaining = Math.max(0, driveState.totalDistance - driveState.traveled);
  setText('routeHint', driveState.paused ? `已暂停 · 剩余 ${Math.round(remaining)} m` : `车辆行驶中 · 剩余 ${Math.round(remaining)} m`);
  setText('driveRemaining', `剩余 ${(remaining / 1000).toFixed(2)} km`);
}

function animateDrive(now) {
  const state = driveState;
  if (!state || state.token !== animationToken) return;
  if (!state.paused) {
    const delta = Math.min(0.3, Math.max(0, (now - state.lastAt) / 1000));
    state.elapsed += delta * state.speed;
  }
  state.lastAt = now;
  const progress = Math.min(1, state.elapsed / state.duration);
  const traveled = progress * state.totalDistance;
  state.traveled = traveled;
  const position = positionAtDistance(state, traveled);
  state.vehicle.setLatLng(position);
  vehicleLastPosition = position;
  vehicleLastEdgeIndex = edgeIndexAtDistance(state, traveled);
  const remaining = Math.max(0, state.totalDistance - traveled);
  setText('routeHint', state.paused ? `已暂停 · 剩余 ${Math.round(remaining)} m` : `车辆行驶中 · 剩余 ${Math.round(remaining)} m`);
  setText('driveRemaining', `剩余 ${(remaining / 1000).toFixed(2)} km`);
  setText('progressValue', `${Math.round(progress * 100)}%`);
  $('routeProgress').style.width = `${progress * 100}%`;
  if (progress >= 1) {
    driveState = null;
    busy = false;
    setButtons(false);
    setText('resultBadge', '已完成');
    setText('routeHint', '已抵达终点');
    setText('driveRemaining', '已抵达终点');
    setStatus('车辆已抵达终点', 'ready');
    const pause = $('drivePauseBtn');
    if (pause) pause.hidden = true;
    const speed = $('driveSpeed');
    if (speed) {
      speed.disabled = true;
      const speedLabel = speed.closest('.drive-status-speed');
      if (speedLabel) speedLabel.hidden = true;
    }
    return;
  }
  requestAnimationFrame(animateDrive);
}

async function drive() {
  if (busy) return;
  if (activeRoute.length < 2) {
    if (multiRouteCandidates[selectedMultiRouteIndex]) await startCandidateDrive(selectedMultiRouteIndex);
    return;
  }
  cancelAnimations();
  layers.driveBubble.clearLayers();
  const path = buildDrivePath();
  if (path.points.length < 2) {
    setStatus('当前路线缺少几何，无法行驶', 'error');
    return;
  }
  if ($('routeDock')?.hidden) openDock('summary');
  busy = true;
  setButtons(true);
  setText('resultBadge', '行驶中');
  setStatus('模拟车辆沿路线行驶…', 'live');
  showDriveControls();
  setText('progressValue', '0%');
  const progressBar = $('routeProgress');
  if (progressBar) progressBar.style.width = '0%';
  setText('driveRemaining', `剩余 ${(path.totalDistance / 1000).toFixed(2)} km`);
  const vehicle = L.marker(path.points[0], {
    icon: L.divIcon({ className: 'vehicle-marker', html: '<span>●</span>', iconSize: [21, 21], iconAnchor: [10.5, 10.5] }),
    interactive: false
  }).addTo(layers.vehicle);
  vehicleMarker = vehicle;
  driveState = {
    token: animationToken,
    vehicle,
    points: path.points,
    cumulative: path.cumulative,
    totalDistance: path.totalDistance,
    duration: path.duration,
    edgeStarts: path.edgeStarts,
    elapsed: 0,
    traveled: 0,
    paused: false,
    speed: Number($('driveSpeed')?.value) || 1,
    lastAt: performance.now()
  };
  requestAnimationFrame(animateDrive);
}

function syncTrafficButton() {
  const button = $('trafficBtn');
  if (!button) return;
  const active = Boolean(trafficScenarioState && trafficScenarioState.level !== 'off');
  button.innerHTML = `<span class="button-icon">≋</span>${active ? '清空拥堵' : '模拟拥堵'}`;
}

function toggleTraffic() {
  if (busy) return;
  if (trafficScenarioState && trafficScenarioState.level !== 'off') {
    clearTrafficLayer();
    setStatus('已清除模拟拥堵，下一次规划按常态路况计算', 'ready');
    return;
  }
  const level = $('trafficLevel');
  if (level && (!level.value || level.value === 'off')) level.value = 'moderate';
  const button = $('trafficBtn');
  if (button) button.disabled = true;
  loadTrafficScenario()
    .then(() => {
      if (trafficScenarioState) setStatus('已模拟拥堵，点“路线”按当前路况规划', 'live');
    })
    .finally(() => {
      if (button) button.disabled = false;
      syncTrafficButton();
    });
}

function setPanelCollapsed(side, collapsed) {
  const workspace = document.querySelector('.workspace');
  const isLeft = side === 'left';
  const className = isLeft ? 'left-panel-collapsed' : 'right-panel-collapsed';
  const button = $(isLeft ? 'leftPanelToggle' : 'rightPanelToggle');
  if (!button) return;
  if (isLeft) leftPanelCollapsed = collapsed;
  else rightPanelCollapsed = collapsed;
  workspace.classList.toggle(className, collapsed);
  button.setAttribute('aria-pressed', String(collapsed));
  button.setAttribute('aria-label', `${collapsed ? '展开' : '收起'}${isLeft ? '左侧功能栏' : '右侧路线栏'}`);
  button.textContent = isLeft ? (collapsed ? '›' : '‹') : (collapsed ? '‹' : '›');
  window.setTimeout(refreshMapSize, 180);
}

function setStageActive(stage) {
  activeStage = stage;
  document.querySelectorAll('[data-mode]').forEach((button) => {
    const active = button.dataset.mode === stage;
    button.classList.toggle('is-active', active);
    button.setAttribute('aria-pressed', String(active));
  });
  document.querySelectorAll('[data-stage-page]').forEach((page) => {
    const active = page.dataset.stagePage === stage;
    page.classList.toggle('is-active', active);
    page.hidden = !active;
  });
  if (stage !== 'algorithms') lastNonAlgorithmStage = stage;
}

function openStage(stage, options = {}) {
  if (stage === 'algorithms') {
    setStageActive('algorithms');
    setNavigationPanelOpen(false);
    $('analysisOpenBtn')?.click();
    return;
  }
  const analysis = $('analysisPanel');
  if (analysis) analysis.hidden = true;
  setStageActive(stage);
  setNavigationPanelOpen(options.open !== false);
  if (stage === 'alternatives') updateAltEndpoints();
}

function setNavigationPanelOpen(open) {
  const workspace = document.querySelector('.workspace');
  if (!workspace) return;
  navigationPanelOpen = open;
  workspace.classList.toggle('menu-open', open);
  workspace.classList.toggle('mode-panel-open', open);
  $('menuTrigger')?.setAttribute('aria-expanded', String(open));
  if (!open && $('routeHistoryDetails')) $('routeHistoryDetails').open = false;
  renderRouteHistory();
  window.setTimeout(refreshMapSize, 180);
}

map.on('click', async (event) => {
  if (busy) return;
  clearMultiRouteResult();
  // 后端负责吸附和路径计算，点击地图时只记录原始经纬度。
  openStage('plan');
  try {
    const kind = clickSelectStart ? 'start' : 'end';
    if (kind === 'start') {
      activeRouteHistoryItem = null;
      renderRouteComparison(null);
      setPlanKicker(routeSequence + 1);
    }
    const closest = setEndpointFromLatLng(kind, event.latlng);
    if (!closest) return;
    setStatus(kind === 'start' ? '起点已记录 · 请继续点击终点' : '终点已记录 · 点击路线开始规划', 'ready');
    clickSelectStart = !clickSelectStart; activeRoute = []; activeRouteEdges = []; activeRouteEnergy = null; draw(); syncTrafficControls();
    updateNavStopSummary();
  } catch (error) {
    console.error('地图选点失败', error);
    setStatus(`选点失败 · ${error.message || '请稍后重试'}`, 'ready');
  }
});

$('planBtn').addEventListener('click', runPlan);
$('multiRouteBtn').addEventListener('click', runMultiRoute);
$('trafficScenarioBtn').addEventListener('click', loadTrafficScenario);
$('clearTrafficBtn')?.addEventListener('click', () => {
  clearTrafficLayer();
  setStatus('已清除拥堵图层，下一次规划按常态路况计算', 'ready');
});
$('offRouteBtn').addEventListener('click', () => rerouteWithTraffic('off_route'));
$('batteryRerouteBtn').addEventListener('click', () => rerouteWithTraffic('battery'));
$('trafficRerouteBtn').addEventListener('click', () => rerouteWithTraffic('traffic'));
$('closedRerouteBtn').addEventListener('click', () => rerouteWithTraffic('closed'));
$('manualRerouteBtn').addEventListener('click', () => rerouteWithTraffic('manual'));
$('clearClosureBtn').addEventListener('click', () => {
  closedTrafficEdges.clear();
  if (trafficScenarioState) renderTrafficLayer(trafficScenarioState);
  setText('trafficExperimentStatus', '已清除全部人工封路');
  renderTrafficSummary();
  syncTrafficControls();
});
$('customEventType').addEventListener('change', () => {
  const defaults = trafficEventDefaults($('customEventType').value);
  $('customEventFactor').value = defaults.factor.toFixed(1);
  $('customEventSpeed').value = defaults.speed == null ? '' : String(defaults.speed);
  $('customEventClosed').checked = Boolean(defaults.closed);
});
$('customEventEdge').addEventListener('change', () => {
  const value = $('customEventEdge').value;
  if (value) $('customEventEdgeId').value = value;
});
$('addCustomEventBtn').addEventListener('click', addCustomTrafficEvent);
$('clearCustomEventsBtn').addEventListener('click', clearCustomTrafficEvents);
$('customEventList').addEventListener('click', (event) => {
  const button = event.target.closest('[data-custom-event-index]');
  if (!button) return;
  const index = Number(button.dataset.customEventIndex);
  if (!Number.isInteger(index) || index < 0 || index >= customTrafficEvents.length) return;
  customTrafficEvents.splice(index, 1);
  lastTrafficDiagnostics = null;
  renderCustomTrafficEvents();
  setStatus('已删除自定义交通事件', 'ready');
});
$('drivePauseBtn').addEventListener('click', toggleDrivePause);
$('driveSpeed').addEventListener('change', () => {
  if (driveState) {
    driveState.lastAt = performance.now();
    driveState.speed = Number($('driveSpeed').value) || 1;
  }
});
$('contractionBtn').addEventListener('click', contractions);
$('trafficBtn').addEventListener('click', toggleTraffic);
$('callExternalRoutes').addEventListener('change', (event) => {
  if (!event.target.checked) clearExternalRouteResult();
  if (event.target.checked) queryExternalRoutes();
  if (!busy) setStatus(event.target.checked ? '已启用外部路线查询' : '已关闭外部路线查询', 'ready');
});
$('externalRouteSummary').addEventListener('change', (event) => {
  const control = event.target.closest('[data-external-provider]');
  if (!control) return;
  toggleExternalRouteProvider(control.dataset.externalProvider, control.checked);
});
$('regionBtn').addEventListener('click', loadRegion);
$('basemapSelect').addEventListener('change', (event) => setBasemap(event.target.value));
$('skinSelect').addEventListener('change', (event) => applySkin(event.target.value));
$('algorithm').addEventListener('change', () => {
  syncChReplayButton();
  setText('strategyLabel', `${$('algorithm').value} · ${$('routeMode').value}`);
  if (!busy) setStatus(`已切换搜索算法 · ${$('algorithm').value}`, 'ready');
});
$('routeMode').addEventListener('change', () => { if (!busy) { selectRouteFromSettings(); setStatus(`已切换路线目标 · ${$('routeMode').value}`, 'ready'); } });
$('trafficLevel').addEventListener('change', () => {
  if (!busy) setText('trafficExperimentStatus', `已选择${$('trafficLevel').selectedOptions[0].text}，点击“加载交通图层”后生效`);
});
$('trafficTimeStep').addEventListener('change', () => {
  if (!busy) setText('trafficExperimentStatus', '场景步长已修改，点击“加载交通图层”后生效');
});
$('trafficSeed').addEventListener('change', () => {
  if (!busy) setText('trafficExperimentStatus', '随机种子已修改，点击“加载交通图层”后生效');
});
$('fitBtn').addEventListener('click', () => { if (activeRoute.length > 1) map.fitBounds(L.latLngBounds(latLngs(activeRoute)), { paddingTopLeft: [75, 75], paddingBottomRight: [75, 240], animate: true }); });
$('mapSearchBtn').addEventListener('click', runMapSearch);
$('mapSearchInput').addEventListener('keydown', (event) => { if (event.key === 'Enter') runMapSearch(); });
$('applyCoordinateBtn').addEventListener('click', applyCoordinateEndpoints);
$('panelCloseBtn')?.addEventListener('click', () => setNavigationPanelOpen(false));
$('modePanelCloseBtn')?.addEventListener('click', () => setNavigationPanelOpen(false));
document.querySelectorAll('[data-mode]').forEach((button) => {
  button.addEventListener('click', () => {
    const mode = button.dataset.mode;
    if (mode === 'algorithms') {
      openStage('algorithms');
      return;
    }
    if (mode === activeStage && navigationPanelOpen) setNavigationPanelOpen(false);
    else openStage(mode);
  });
});
$('analysisCloseBtn')?.addEventListener('click', () => {
  setStageActive(lastNonAlgorithmStage);
});
$('multiRouteMapLegend')?.addEventListener('click', (event) => {
  const item = event.target.closest('[data-map-legend-index]');
  if (item) selectMultiRouteCandidate(Number(item.dataset.mapLegendIndex));
});
$('insightCloseBtn').addEventListener('click', () => setRouteSummaryCollapsed(true));
$('routeHistoryList').addEventListener('click', (event) => {
  const item = event.target.closest('[data-history-index]');
  if (item) restoreRouteHistory(Number(item.dataset.historyIndex));
});
$('multiRouteList').addEventListener('click', (event) => {
  const driveAction = event.target.closest('[data-drive-index]');
  if (driveAction) {
    startCandidateDrive(Number(driveAction.dataset.driveIndex));
    return;
  }
  const item = event.target.closest('[data-multi-route-index]');
  if (item) selectMultiRouteCandidate(item.dataset.multiRouteIndex);
});
document.querySelectorAll('[data-dock-tab]').forEach((button) => {
  button.addEventListener('click', () => {
    if (!button.disabled) setDockPage(button.dataset.dockTab);
  });
});
$('shareRouteBtn')?.addEventListener('click', shareRoute);
$('exportGpxBtn')?.addEventListener('click', () => exportRoute('gpx'));
$('exportGeoJsonBtn')?.addEventListener('click', () => exportRoute('geojson'));
$('networkContrast').addEventListener('change', (event) => {
  networkContrast = event.target.checked;
  draw();
  setStatus(networkContrast ? '已启用底图压暗' : '已关闭底图压暗', 'ready');
});
let initialSkin = 'rose';
try { initialSkin = window.localStorage.getItem('g4-navigation-skin') || 'rose'; } catch (error) { /* storage may be disabled */ }
applySkin(initialSkin, false);
setStageActive('plan');
renderRouteHistory();
syncChReplayButton();
populateCustomEventEdges();
renderCustomTrafficEvents();
renderEnergySummary(null);
initDockResize();
syncTrafficControls();
draw(); updateMetrics(false); setStatus('正在连接后端路网…', 'live');
setText('routeHint', '点击地图选择起点和终点');
window.setTimeout(() => { refreshMapSize(); }, 120);
waitForBackendReady(120000).then((ready) => {
  if (ready) setStatus('后端路网已就绪 · 可直接在地图上选择起终点', 'ready');
  else setStatus('后端路网加载超时，请检查服务是否启动', 'error');
});
const sharedRouteState = readSharedRoute();
if (sharedRouteState) {
  window.setTimeout(() => { restoreSharedRoute(sharedRouteState); }, 400);
}
