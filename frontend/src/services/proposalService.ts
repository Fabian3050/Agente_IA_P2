import { ms4Client } from './api'
import type { MetadataProposal, ProposalState } from '../types'

export interface CurateRequest {
  action: 'APPROVE' | 'REJECT'
  modified_value?: string
  curator_id?: string
  notes?: string
}

export interface CSVExportResult {
  message: string
  files: Array<{
    filename: string
    columns: string[]
    rows_count: number
    content: string
  }>
  total_exported: number
  omitted_count: number
}

export const proposalService = {
  async listProposals(params?: { state?: ProposalState; item_id?: string; field_name?: string }): Promise<any[]> {
    try {
      const res = await ms4Client.get<any>('/v3/proposals', { params: { status_filter: params?.state, ...params } })
      if (Array.isArray(res.data)) return res.data
      if (Array.isArray(res.data?.items)) return res.data.items
      return []
    } catch {
      return []
    }
  },

  async getQueue(params?: { estado?: string; tipo_falencia?: string; page?: number; size?: number; q?: string }): Promise<{ total: number; page: number; size: number; items: any[] }> {
    try {
      const res = await ms4Client.get<any>('/dspace/enrichment-queue', { params })
      return res.data || { total: 0, page: 0, size: 50, items: [] }
    } catch {
      return { total: 0, page: 0, size: 50, items: [] }
    }
  },

  // Bounded requests; no silent truncation or swallowed errors for bulk operations.
  async getAllQueue(estado: string): Promise<any[]> {
    const items = new Map<string, any>()
    for (let page = 0; ; page++) {
      const res = await ms4Client.get('/dspace/enrichment-queue', { params: { estado, page, size: 200 } })
      const data = res.data
      for (const row of data.items || []) items.set(row.id, row)
      if (!data.items?.length || (page + 1) * 200 >= data.total) break
    }
    return [...items.values()]
  },

  async verifyBatch(filename: string): Promise<any> {
    const res = await ms4Client.post('/batches/' + encodeURIComponent(filename) + '/verify', null, { timeout: 0 })
    return res.data
  },

  async getDashboardStats(): Promise<any> {
    try {
      const res = await ms4Client.get('/dspace/dashboard-stats')
      return res.data
    } catch (err) {
      console.error('Error obteniendo dashboard-stats desde BD:', err)
      return null
    }
  },

  async getReportsAnalytics(period: string = 'month'): Promise<any> {
    try {
      const res = await ms4Client.get('/dspace/reports/analytics', { params: { period } })
      return res.data
    } catch (err) {
      console.error('Error obteniendo analítica de reportes:', err)
      return null
    }
  },

  async getValidationRecords(orcid?: string): Promise<any[]> {
    const res = await ms4Client.get('/dspace/validation-records', {
      params: orcid ? { orcid } : undefined
    })
    return Array.isArray(res.data) ? res.data : []
  },

  async validateRecord(itemId: string | number): Promise<any> {
    const res = await ms4Client.post(`/dspace/validation-records/${itemId}/validate`)
    return res.data
  },

  async approveQueueItem(id: number | string, userId?: string): Promise<any> {
    const res = await ms4Client.post(`/dspace/enrichment-queue/${id}/approve`, null, {
      params: userId ? { user_id: userId } : undefined
    })
    return res.data
  },

  async rejectQueueItem(id: number | string, reason?: string, userId?: string): Promise<any> {
    const res = await ms4Client.post(`/dspace/enrichment-queue/${id}/reject`, { reason, user_id: userId })
    return res.data
  },

  async openQueueItem(id: number | string, userId?: string): Promise<any> {
    const res = await ms4Client.post(`/dspace/enrichment-queue/${id}/open`, { user_id: userId })
    return res.data
  },

  async requeueQueueItem(id: number | string, userId?: string): Promise<any> {
    const res = await ms4Client.post(`/dspace/enrichment-queue/${id}/requeue`, { user_id: userId })
    return res.data
  },

  async getCurationCatalog(): Promise<Record<'OCDE' | 'ODS', Array<{code: string; name: string}>>> {
    const res = await ms4Client.get('/dspace/curation-catalog', { timeout: 25000 })
    return res.data
  },

  async getNotifications(): Promise<Array<{ id: string; timestamp: string; level: string; message: string }>> {
    const res = await ms4Client.get('/dspace/notifications', { params: { limit: 20 }, timeout: 15000 })
    return res.data
  },

  async editQueueItem(id: number | string, data: any): Promise<any> {
    const res = await ms4Client.patch(`/dspace/enrichment-queue/${id}`, data)
    return res.data
  },

  async getQueueStats(): Promise<{ total_en_cola: number; por_estado: Record<string, number> }> {
    try {
      const res = await ms4Client.get<any>('/dspace/enrichment-queue/stats')
      return res.data || { total_en_cola: 0, por_estado: {} }
    } catch {
      return { total_en_cola: 0, por_estado: {} }
    }
  },

  async getCountMissing(saveToDb: boolean = false, useCache: boolean = true): Promise<any> {
    try {
      const res = await ms4Client.get<any>('/dspace/count-missing', {
        params: { save_to_db: saveToDb, use_cache: useCache },
        timeout: saveToDb && !useCache ? 180000 : 120000
      })
      return res.data
    } catch (err: any) {
      console.error('Error en getCountMissing:', err)
      throw err
    }
  },

  async getMetricsHistory(limit: number = 30): Promise<any[]> {
    try {
      const res = await ms4Client.get<any[]>('/dspace/metrics-history', { params: { limit } })
      return Array.isArray(res.data) ? res.data : []
    } catch {
      return []
    }
  },

  async getProposal(id: string): Promise<MetadataProposal | null> {
    try {
      const res = await ms4Client.get<MetadataProposal>(`/v3/proposals/${id}`)
      return res.data
    } catch {
      return null
    }
  },

  async curateProposal(id: string, req: CurateRequest): Promise<MetadataProposal> {
    const res = await ms4Client.post<MetadataProposal>(`/v3/proposals/${id}/curate`, req)
    return res.data
  },

  async exportCSV(items: Array<{ item_id: string; last_modified_dspace?: string; proposal_ids?: string[] }>): Promise<CSVExportResult> {
    const res = await ms4Client.post<CSVExportResult>('/v3/proposals/export-csv', { items })
    return res.data
  },

  async previewApprovedQueueCSV(): Promise<{
    status: string
    total_exported: number
    columns: string[]
    rows: Array<Record<string, any>>
  }> {
    const res = await ms4Client.get('/dspace/enrichment-queue/export-csv/preview')
    return res.data
  },

  async exportApprovedQueueCSV(params: { user_id?: string; user_name?: string; user_email?: string }): Promise<{
    status: string
    total_exported: number
    batches: Array<{ batch_filename: string; columns: string[]; total_rows: number; proposal_ids: string[]; csv_content: string }>
  }> {
    const res = await ms4Client.post('/dspace/enrichment-queue/export-csv', params)
    return res.data
  },

  async detectMissing(items: Array<{ item_id: string; title: string; missing_fields: string[]; doi?: string; last_modified_dspace?: string }>) {
    const res = await ms4Client.post('/v3/proposals/detect-missing', { items })
    return res.data
  },

  async enrichQueueItem(idOrUuid: string): Promise<any> {
    const config = { timeout: 180000 }
    if (/^\d+$/.test(idOrUuid)) {
      const res = await ms4Client.post(`/dspace/enrich/${idOrUuid}`, null, config)
      return res.data
    } else {
      const res = await ms4Client.post(`/dspace/enrich-by-uuid/${idOrUuid}`, null, config)
      return res.data
    }
  },

  async enrichBatch(limit: number = 10): Promise<any> {
    const res = await ms4Client.post('/dspace/enrich-next', null, { params: { limit }, timeout: 300000 })
    return res.data
  },

  async preImportCheck(filename: string): Promise<any> {
    const res = await ms4Client.post(`/batches/${encodeURIComponent(filename)}/pre-import-check`)
    return res.data
  },

  async markLoaded(id: string): Promise<MetadataProposal> {
    const res = await ms4Client.post<MetadataProposal>(`/v3/proposals/${id}/mark-loaded`)
    return res.data
  },

  async markClosed(id: string): Promise<MetadataProposal> {
    const res = await ms4Client.post<MetadataProposal>(`/v3/proposals/${id}/mark-closed`)
    return res.data
  },

  async getCampaignStatus(): Promise<any> {
    try {
      const res = await ms4Client.get('/dspace/campaign/status')
      return res.data
    } catch {
      return null
    }
  },

  async startCampaign(params: {
    classify_with_ai?: boolean
    auto_harvest?: boolean
    batch_size?: number
    curator_name?: string
    curator_id?: string
  } = {}): Promise<any> {
    const res = await ms4Client.post('/dspace/campaign/start', null, { params })
    return res.data
  },

  async stopCampaign(): Promise<any> {
    const res = await ms4Client.post('/dspace/campaign/stop')
    return res.data
  },

  async resetCampaign(): Promise<any> {
    const res = await ms4Client.post('/dspace/campaign/reset')
    return res.data
  }
}

