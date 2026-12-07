import type {
  AuditLog,
  AuthProviders,
  AuthStatus,
  Category,
  Coupon,
  CreditStatus,
  Customer,
  MarketOverview,
  Order,
  Product,
  ProductMarketDetail,
  ProductVariant,
  StaffCustomer,
  StaffProfile,
  StoreSettings,
  StoreStatus,
  WalletSummary
} from './types'

const API = '/api/v1'
const CACHE_PREFIX = 'whale-api:'

function clearApiCache() {
  try {
    Object.keys(localStorage)
      .filter(key => key.startsWith(CACHE_PREFIX))
      .forEach(key => localStorage.removeItem(key))
  } catch { /* storage unavailable */ }
}

function cachedRequest<T>(path: string, ttlMs: number): Promise<T> {
  const key = CACHE_PREFIX + path
  try {
    const raw = localStorage.getItem(key)
    if (raw) {
      const entry = JSON.parse(raw) as { t: number; v: T }
      if (Date.now() - entry.t < ttlMs) return Promise.resolve(entry.v)
    }
  } catch { /* ignore broken cache */ }
  return request<T>(path).then(value => {
    try { localStorage.setItem(key, JSON.stringify({ t: Date.now(), v: value })) } catch { /* quota */ }
    return value
  })
}

async function request<T>(path: string, options?: RequestInit): Promise<T> {
  if (options?.method && options.method !== 'GET') clearApiCache()
  const response = await fetch(`${API}${path}`, {
    ...options,
    credentials: 'include',
    headers: { 'Content-Type': 'application/json', ...options?.headers }
  })
  if (!response.ok) {
    let message = `Request failed (${response.status})`
    try {
      const body = await response.json()
      if (typeof body.detail === 'string') {
        message = body.detail
      } else if (Array.isArray(body.detail)) {
        // FastAPI validation errors: show which field failed and why.
        message = body.detail
          .map((item: { loc?: Array<string | number>; msg?: string }) => {
            const field = Array.isArray(item.loc)
              ? item.loc.filter(part => part !== 'body').join('.')
              : ''
            return field ? `${field}: ${item.msg ?? 'invalid'}` : item.msg ?? 'invalid'
          })
          .join('；')
      }
    } catch { /* response had no JSON body */ }
    throw new Error(message)
  }
  if (response.status === 204) return undefined as T
  return response.json() as Promise<T>
}

export const api = {
  // Include zero-stock products so the storefront can render an explicit sold-out state.
  products: () => cachedRequest<Product[]>('/products?limit=100', 60_000),
  categories: () => cachedRequest<Category[]>('/categories', 300_000),
  customers: () => request<Customer[]>('/customers?limit=100'),
  customer: (id: number) => request<Customer>(`/customers/${id}`),
  customerOrders: (id: number) => request<Order[]>(`/customers/${id}/orders`),
  creditStatus: (id: number) => request<CreditStatus>(`/orders/customers/${id}/credit-status`),
  manualLogin: (data: { email: string; first_name?: string; last_name?: string }) =>
    request<{ message: string }>('/auth/login/manual', { method: 'POST', body: JSON.stringify(data) }),
  staffLogin: (data: { email: string; password: string }) =>
    request<{ message: string }>('/auth/staff/login', { method: 'POST', body: JSON.stringify(data) }),
  phoneLogin: (data: { phone: string; first_name?: string; last_name?: string }) =>
    request<{ message: string }>('/auth/login/phone', { method: 'POST', body: JSON.stringify(data) }),
  passwordLogin: (email: string, password: string) =>
    request<{ message: string }>('/auth/login/password', {
      method: 'POST',
      body: JSON.stringify({ email, password })
    }),
  studentLogin: (data: { seiue_id: number; name: string; phone?: string }) =>
    request<{ message: string }>('/auth/login/student', { method: 'POST', body: JSON.stringify(data) }),
  authProviders: () => request<AuthProviders>('/auth/providers'),
  authStatus: () => request<AuthStatus>('/auth/me'),

  // Wallet
  wallet: () => request<WalletSummary>('/account/wallet'),
  topUp: (amount: string, note?: string) =>
    request<WalletSummary>('/account/wallet/topup', {
      method: 'POST',
      body: JSON.stringify({ amount, note })
    }),

  // Storefront status
  storeStatus: () => request<StoreStatus>('/store/status'),

  // Volunteer console
  staffMe: () => request<StaffProfile>('/staff/me'),
  staffOrders: (fulfillment?: 'waiting' | 'done') =>
    request<Order[]>(`/staff/orders${fulfillment ? `?fulfillment_status=${fulfillment}` : ''}`),
  staffFulfill: (id: number) =>
    request<Order>(`/staff/orders/${id}/fulfill`, { method: 'POST' }),
  staffReopen: (id: number) =>
    request<Order>(`/staff/orders/${id}/reopen`, { method: 'POST' }),
  staffSettings: () => request<StoreSettings>('/staff/settings'),
  staffSaveSettings: (data: Partial<StoreSettings>) =>
    request<StoreSettings>('/staff/settings', { method: 'PATCH', body: JSON.stringify(data) }),
  staffUsers: (search?: string) =>
    request<StaffCustomer[]>(`/staff/users${search ? `?search=${encodeURIComponent(search)}` : ''}`),
  staffUpdateUser: (
    id: number,
    data: {
      role?: string
      permissions?: string[]
      blocked?: boolean
      loyalty_points?: number
      balance_delta?: string
      note?: string
    }
  ) => request<StaffCustomer>(`/staff/users/${id}`, { method: 'PATCH', body: JSON.stringify(data) }),
  staffSetPassword: (id: number, password: string) =>
    request<{ message: string }>(`/staff/users/${id}/password`, {
      method: 'POST',
      body: JSON.stringify({ password })
    }),
  staffLogs: () => request<AuditLog[]>('/staff/logs'),
  staffCharge: (id: number, amount: string, note?: string) =>
    request<StaffCustomer>(`/staff/users/${id}/charge`, {
      method: 'POST',
      body: JSON.stringify({ amount, note })
    }),
  logout: () => request<{ message: string }>('/auth/logout', { method: 'POST' }),
  payOrder: (id: number) => request<Order>(`/orders/${id}/pay`, { method: 'POST' }),
  settleAll: (customerId: number) => request<Order[]>(`/orders/customers/${customerId}/settle-all`, { method: 'POST' }),
  createCustomer: (data: Pick<Customer, 'first_name' | 'last_name' | 'email' | 'phone'>) =>
    request<Customer>('/customers', { method: 'POST', body: JSON.stringify(data) }),
  updateCustomer: (id: number, data: Partial<Customer>) =>
    request<Customer>(`/customers/${id}`, { method: 'PATCH', body: JSON.stringify(data) }),
  createOrder: (data: {
    customer_id: number
    pickup_time?: string
    payment_method: 'cash' | 'wechat' | 'alipay' | 'balance' | 'pay_later'
    payment_status: 'pending' | 'paid'
    credit_days?: number
    items: Array<{ product_id: number; quantity: number; customization?: string; variant_id?: number; temperature_variant_id?: number }>
  }) => request<Order>('/orders', { method: 'POST', body: JSON.stringify(data) }),

  adminLogin: (email: string, password: string) =>
    request<{ message: string }>('/auth/admin/login', {
      method: 'POST',
      body: JSON.stringify({ email, last_name: password }),
    }),
  adminStatus: () => request<{ authenticated: boolean }>('/auth/admin/status'),
  adminLogout: () =>
    request<{ message: string }>('/auth/admin/logout', { method: 'POST' }),

  // Admin-only data endpoints
  allOrders: (status?: string) => request<Order[]>(status ? `/orders?payment_status=${status}&limit=200` : '/orders?limit=200'),
  updateOrderStatus: (id: number, payment_status: string) =>
    request<Order>(`/orders/${id}`, { method: 'PATCH', body: JSON.stringify({ payment_status }) }),
  createProduct: (data: Omit<Product, 'product_id' | 'variants'>) =>
    request<Product>('/products', { method: 'POST', body: JSON.stringify(data) }),
  updateProduct: (id: number, data: Partial<Omit<Product, 'variants'>>) =>
    request<Product>(`/products/${id}`, { method: 'PATCH', body: JSON.stringify(data) }),
  deleteProduct: (id: number) => request<void>(`/products/${id}`, { method: 'DELETE' }),
  createVariant: (productId: number, data: { name: string; group_name?: string; price_delta: string; stock_quantity: number | null; sort_order: number }) =>
    request<ProductVariant>(`/products/${productId}/variants`, {
      method: 'POST',
      body: JSON.stringify(data)
    }),
  updateVariant: (
    productId: number,
    variantId: number,
    data: { name?: string; group_name?: string; price_delta?: string; stock_quantity?: number | null; sort_order?: number }
  ) =>
    request<ProductVariant>(`/products/${productId}/variants/${variantId}`, {
      method: 'PATCH',
      body: JSON.stringify(data)
    }),
  deleteVariant: (productId: number, variantId: number) =>
    request<void>(`/products/${productId}/variants/${variantId}`, { method: 'DELETE' }),
  adjustStock: (id: number, quantity_change: number) =>
    request<{ product_id: number; stock_quantity: number }>(`/products/${id}/stock`, {
      method: 'PATCH',
      body: JSON.stringify({ quantity_change })
    }),

  // Coupons: list the active catalogue and claim one (increments server-side counter).
  coupons: () => cachedRequest<Coupon[]>('/coupons', 60_000),
  couponsAll: () => request<Coupon[]>('/coupons?active_only=false'),
  createCoupon: (body: { code: string; title: string; description?: string | null; discount_percent: number; is_active?: boolean; valid_from?: string | null; valid_until?: string | null; max_claims?: number | null; sort_order?: number }) =>
    request<Coupon>('/coupons', { method: 'POST', body: JSON.stringify(body) }),
  updateCoupon: (id: number, body: Partial<{ code: string; title: string; description: string | null; discount_percent: number; is_active: boolean; valid_from: string | null; valid_until: string | null; max_claims: number | null; sort_order: number }>) =>
    request<Coupon>(`/coupons/${id}`, { method: 'PATCH', body: JSON.stringify(body) }),
  deleteCoupon: (id: number) => request<void>(`/coupons/${id}`, { method: 'DELETE' }),
  unclaimCoupon: (couponId: number) =>
    request<void>(`/coupons/${couponId}/unclaim`, { method: 'POST' }),
  claimCoupon: (couponId: number) =>
    request<{
      coupon_id: number
      code: string
      title: string
      description: string | null
      discount_percent: number
      message: string
    }>(`/coupons/${couponId}/claim`, { method: 'POST' }),

  // Fetch a single order (used by the payment page to poll payment status).
  getOrder: (id: number) => request<Order>(`/orders/${id}`),

  // Create (or refresh) the WeChat native QR code for a pending order.
  createWechatPayment: (orderId: number) =>
    request<{ order_id: number; paid: boolean; qr_url: string | null; out_trade_no?: string }>(
      `/payments/wechat/orders/${orderId}`,
      { method: 'POST' }
    ),

  // Market analytics — read-only storefront sales intel.
  marketOverview: (range = '7d') => request<MarketOverview>(`/stats/overview?range=${range}`),
  productMarketDetail: (id: number, recent = 20) =>
    request<ProductMarketDetail>(`/stats/products/${id}?recent=${recent}`),
}
