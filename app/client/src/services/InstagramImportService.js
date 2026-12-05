import Api from './Api'

const endpoint = '/api/instagram-imports'
// Paired with the server's session, Origin and custom-header checks. Never send
// these requests to an Instagram URL; only the backend accepts source URLs.
const requestConfig = { headers: { 'X-Requested-With': 'XMLHttpRequest' } }

const service = {
  list() {
    return Api().get(endpoint, requestConfig)
  },
  folders() {
    return Api().get(`${endpoint}/folders`, requestConfig)
  },
  create({ url, folder_id, permission_confirmed }) {
    return Api().post(endpoint, { url, folder_id, permission_confirmed }, requestConfig)
  },
  cancel(id) {
    return Api().post(`${endpoint}/${encodeURIComponent(id)}/cancel`, {}, requestConfig)
  },
  resume(id) {
    return Api().post(`${endpoint}/${encodeURIComponent(id)}/resume`, {}, requestConfig)
  },
  retryIndex(id) {
    return Api().post(`${endpoint}/${encodeURIComponent(id)}/retry-index`, {}, requestConfig)
  },
}

export default service
