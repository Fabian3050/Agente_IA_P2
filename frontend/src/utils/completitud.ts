export interface CompletitudDetalle {
  financiamiento: boolean
  resumen: boolean
  palabrasClave: boolean
  areaOcde: boolean
  areaOds: boolean
  derechosAcceso: boolean
}

export interface CompletitudResult {
  completitud: number
  completitudPre: number
  detalle: CompletitudDetalle
}

/**
 * Calcula el porcentaje real de completitud (0-100%) sobre los 6 metadatos enriquecidos objetivo:
 * 1. Fuente de financiamiento
 * 2. Resumen (abstract)
 * 3. Palabras clave
 * 4. Área OCDE
 * 5. Área ODS
 * 6. Derechos de acceso
 */
export const calculateRecordCompletitud = (
  item: any,
  recMeta: any = {},
  kws: string[] = [],
  fundingArr: string[] = []
): CompletitudResult => {
  const isNonEmptyToken = (val: any): boolean =>
    typeof val === 'string' &&
    Boolean(val.trim()) &&
    !['[]', 'null', 'none', 'undefined'].includes(val.trim().toLowerCase())

  const hasFunding = Boolean(
    (Array.isArray(fundingArr) && fundingArr.length > 0) ||
      (Array.isArray(item?.fuente_financiamiento) && item.fuente_financiamiento.length > 0) ||
      (Array.isArray(recMeta?.funding) && recMeta.funding.length > 0) ||
      isNonEmptyToken(item?.fuente_financiamiento) ||
      isNonEmptyToken(recMeta?.funding)
  )

  const hasAbstract = Boolean(
    (item?.abstract_enriquecido && String(item.abstract_enriquecido).trim().length > 10) ||
      (item?.resumen_original && String(item.resumen_original).trim().length > 10) ||
      (recMeta?.abstract && String(recMeta.abstract).trim().length > 10)
  )

  const hasKeywords = Boolean(
    (Array.isArray(kws) && kws.length > 0) ||
      (Array.isArray(item?.palabras_clave) && item.palabras_clave.length > 0) ||
      (Array.isArray(recMeta?.keywords) && recMeta.keywords.length > 0) ||
      isNonEmptyToken(item?.palabras_clave)
  )

  const hasOcde = Boolean(
    (Array.isArray(item?.area_ocde) && item.area_ocde.length > 0) ||
      (Array.isArray(recMeta?.area_ocde) && recMeta.area_ocde.length > 0) ||
      isNonEmptyToken(item?.area_ocde) ||
      isNonEmptyToken(recMeta?.area_ocde)
  )

  const hasOds = Boolean(
    (Array.isArray(item?.area_ods) && item.area_ods.length > 0) ||
      (Array.isArray(recMeta?.area_ods) && recMeta.area_ods.length > 0) ||
      isNonEmptyToken(item?.area_ods) ||
      isNonEmptyToken(recMeta?.area_ods)
  )

  const accessVal = String(item?.derechos_acceso || recMeta?.access_rights || recMeta?.derechos_acceso || '').trim().toLowerCase()
  const hasAccessRights = Boolean(accessVal && !['null', 'none', 'undefined', ''].includes(accessVal))

  const countPresent = [hasFunding, hasAbstract, hasKeywords, hasOcde, hasOds, hasAccessRights].filter(Boolean).length
  const completitud = Math.round((countPresent / 6) * 100)

  const tf = String(item?.tipo_falencia || '').toUpperCase()
  const hadAbstract = Boolean(
    (item?.resumen_original && String(item.resumen_original).trim().length > 10) ||
      (tf.length > 0 && !tf.includes('SIN_ABSTRACT') && !tf.includes('SIN_DOI_NI_ABSTRACT') && !tf.includes('SIN_ABSTRACT_CON_DOI'))
  )
  const hadKeywords = Boolean(tf.length > 0 && !tf.includes('SIN_PALABRAS_CLAVE'))
  const hadFunding = Boolean(tf.length > 0 && !tf.includes('SIN_FINANCIAMIENTO'))
  const hadAccessRights = Boolean(
    (hasAccessRights && !tf.includes('SIN_DERECHOS_ACCESO')) ||
      (tf.length > 0 && !tf.includes('SIN_DERECHOS_ACCESO'))
  )

  const countPre = [hadFunding, hadAbstract, hadKeywords, false, false, hadAccessRights].filter(Boolean).length
  const completitudPre = Math.min(completitud, Math.round((countPre / 6) * 100))

  return {
    completitud,
    completitudPre,
    detalle: {
      financiamiento: hasFunding,
      resumen: hasAbstract,
      palabrasClave: hasKeywords,
      areaOcde: hasOcde,
      areaOds: hasOds,
      derechosAcceso: hasAccessRights,
    },
  }
}

export const formatCompletitudDetalle = (row: { completitud?: number; completitudDetalle?: CompletitudDetalle }): string => {
  if (!row.completitudDetalle) return `${row.completitud ?? 0}%`
  const d = row.completitudDetalle
  const presentes: string[] = []
  if (d.financiamiento) presentes.push('Financiamiento')
  if (d.resumen) presentes.push('Resumen')
  if (d.palabrasClave) presentes.push('Palabras clave')
  if (d.areaOcde) presentes.push('Área OCDE')
  if (d.areaOds) presentes.push('Área ODS')
  if (d.derechosAcceso) presentes.push('Derechos de acceso')
  return presentes.length > 0 ? `${presentes.length}/6 metadatos: ${presentes.join(', ')}` : '0/6 metadatos recuperados'
}
