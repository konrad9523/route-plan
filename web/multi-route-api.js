(function () {
  'use strict';

  const CONTRACT_VERSION = 'a2-route-v1';
  const DEFAULT_ENDPOINT = '/api/v1/routes/multi';
  const DEFAULT_DATASET = 'guangdong';
  const DEFAULT_ROUTE_COUNT = 4;

  class MultiRouteApiError extends Error {
    constructor(message, details = {}) {
      super(message);
      this.name = 'MultiRouteApiError';
      Object.assign(this, details);
    }
  }

  function endpoint() {
    const configuredBase = window.G4_API_CONFIG?.multiRouteBaseUrl
      || window.G4_API_CONFIG?.webBaseUrl
      || window.location.origin;
    return `${String(configuredBase).replace(/\/+$/, '')}${DEFAULT_ENDPOINT}`;
  }

  function isFiniteNumber(value) {
    return typeof value === 'number' && Number.isFinite(value);
  }

  function normalizePoint(value, fieldName) {
    if (!value || !isFiniteNumber(Number(value.lat)) || !isFiniteNumber(Number(value.lon))) {
      throw new MultiRouteApiError(`${fieldName} must contain numeric lat and lon`, {
        code: 'INVALID_REQUEST'
      });
    }
    return { lat: Number(value.lat), lon: Number(value.lon) };
  }

  function buildRequest(input = {}) {
    const dataset = String(input.dataset || DEFAULT_DATASET);
    const routeCount = Number(input.route_count ?? DEFAULT_ROUTE_COUNT);
    if (!Number.isInteger(routeCount) || routeCount < 1 || routeCount > 4) {
      throw new MultiRouteApiError('route_count must be an integer from 1 to 4', {
        code: 'INVALID_REQUEST'
      });
    }

    const candidateStrategy = String(input.candidate_strategy || 'objectives');
    if (!['objectives', 'alternatives'].includes(candidateStrategy)) {
      throw new MultiRouteApiError('candidate_strategy must be objectives or alternatives', {
        code: 'INVALID_REQUEST'
      });
    }

    const options = input.options == null ? {} : input.options;
    if (!options || typeof options !== 'object' || Array.isArray(options)) {
      throw new MultiRouteApiError('options must be a JSON object', {
        code: 'INVALID_REQUEST'
      });
    }

    const request = {
      dataset,
      start: normalizePoint(input.start, 'start'),
      end: normalizePoint(input.end, 'end'),
      candidate_strategy: candidateStrategy,
      route_count: routeCount,
      options: { ...options }
    };
    if (input.algorithm != null) request.algorithm = String(input.algorithm);
    if (input.include_snapshots === true) request.include_snapshots = true;
    if (Array.isArray(input.traffic_events)) request.traffic_events = input.traffic_events;
    return request;
  }

  function normalizeGeometry(value, routeIndex) {
    if (!Array.isArray(value)) {
      throw new MultiRouteApiError(`candidates[${routeIndex}].geometry must be an array`, {
        code: 'INVALID_RESPONSE'
      });
    }
    return value.map((point, pointIndex) => {
      try {
        return normalizePoint(point, `candidates[${routeIndex}].geometry[${pointIndex}]`);
      } catch (error) {
        throw new MultiRouteApiError(error.message, { code: 'INVALID_RESPONSE' });
      }
    });
  }

  function normalizeResponse(payload) {
    if (!payload || typeof payload !== 'object' || Array.isArray(payload)) {
      throw new MultiRouteApiError('The multi-route response must be a JSON object', {
        code: 'INVALID_RESPONSE'
      });
    }
    if (payload.schema_version !== CONTRACT_VERSION) {
      throw new MultiRouteApiError('Unsupported multi-route response schema', {
        code: 'CONTRACT_MISMATCH',
        expectedSchema: CONTRACT_VERSION,
        receivedSchema: payload.schema_version || null,
        payload
      });
    }
    if (!Array.isArray(payload.candidates)) {
      throw new MultiRouteApiError('The multi-route response must contain candidates[]', {
        code: 'INVALID_RESPONSE',
        payload
      });
    }

    const candidates = payload.candidates.map((raw, index) => {
      if (!raw || typeof raw !== 'object' || Array.isArray(raw)) {
        throw new MultiRouteApiError(`candidates[${index}] must be an object`, {
          code: 'INVALID_RESPONSE'
        });
      }
      const routeId = raw.route_id ?? raw.id;
      if (routeId == null || String(routeId).trim() === '') {
        throw new MultiRouteApiError(`candidates[${index}] is missing route_id`, {
          code: 'INVALID_RESPONSE'
        });
      }
      return {
        ...raw,
        id: String(raw.id ?? routeId),
        route_id: String(routeId),
        geometry: normalizeGeometry(raw.geometry, index),
        geometry_crs: raw.geometry_crs || 'EPSG:4326',
        edge_ids: Array.isArray(raw.edge_ids) ? [...raw.edge_ids] : [],
        edges: Array.isArray(raw.edges) ? [...raw.edges] : []
      };
    });

    return { ...payload, candidates };
  }

  function errorForStatus(status, payload) {
    const codes = {
      400: 'INVALID_REQUEST',
      404: 'ENDPOINT_NOT_FOUND',
      503: 'SERVICE_NOT_READY',
      500: 'SERVER_ERROR'
    };
    const message = payload?.error || `Multi-route API HTTP ${status}`;
    return new MultiRouteApiError(message, {
      code: payload?.error_code || codes[status] || 'HTTP_ERROR',
      status,
      schemaVersion: payload?.schema_version || null,
      startup: payload?.startup,
      payload
    });
  }

  async function plan(input = {}, { signal } = {}) {
    const request = buildRequest(input);
    let response;
    try {
      response = await fetch(endpoint(), {
        method: 'POST',
        headers: { Accept: 'application/json', 'Content-Type': 'application/json' },
        body: JSON.stringify(request),
        signal
      });
    } catch (error) {
      if (error?.name === 'AbortError') {
        throw new MultiRouteApiError('Multi-route request was cancelled', { code: 'ABORTED' });
      }
      throw new MultiRouteApiError('Multi-route service is unavailable', {
        code: 'NETWORK_ERROR',
        cause: error
      });
    }

    let payload = {};
    try {
      payload = await response.json();
    } catch (_) {
      payload = {};
    }
    if (!response.ok) throw errorForStatus(response.status, payload);
    return normalizeResponse(payload);
  }

  window.G4MultiRouteApi = Object.freeze({
    CONTRACT_VERSION,
    DEFAULT_ENDPOINT,
    buildRequest,
    getEndpoint: endpoint,
    normalizeResponse,
    plan
  });
})();
