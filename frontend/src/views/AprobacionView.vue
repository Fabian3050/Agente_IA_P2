<template>
  <div class="h-full overflow-y-auto">
    <SectionHeader
      title="Aprobación de metadatos"
      description="Revisión y aprobación final de registros enriquecidos por el agente inteligente en estado completado."
    />

    <!-- Counters -->
    <div class="flex gap-4 mb-5 flex-wrap">
      <Card
        v-for="s in counters"
        :key="s.label"
        customClass="flex-1 min-w-[140px] px-4 py-3"
      >
        <p class="text-[11px] text-[#6b7a90] mb-1">{{ s.label }}</p>
        <p class="text-xl font-semibold" :style="{ color: s.color }">{{ s.value }}</p>
      </Card>
    </div>

    <Card v-if="canVerifyExport && exportedRows.length" customClass="mb-4 p-4">
      <h3 class="text-sm font-semibold mb-2">Lotes pendientes de comprobación en DSpace</h3>
      <p class="text-xs text-slate-500 mb-3">Compruebe el lote antes de cargarlo. Después de la importación, verifique los valores de cada publicación.</p>
      <div v-for="batch in exportedBatches" :key="batch" class="flex items-center justify-between gap-3 py-2 border-b border-gray-100">
        <span class="text-xs font-mono break-all">{{ batch }}</span>
        <div class="flex gap-2 shrink-0">
          <button :disabled="verificationBusy" @click="checkBatch(batch)" class="px-3 py-1 text-xs border rounded-md">Comprobar y descargar</button>
          <button :disabled="verificationBusy" @click="verifyBatch(batch)" class="px-3 py-1 text-xs bg-teal-700 text-white rounded-md">Verificar carga</button>
        </div>
      </div>
    </Card>

    <!-- Registros Enriquecidos Card -->
    <Card>
      <div class="p-4 border-b border-gray-50 flex flex-col lg:flex-row lg:items-center justify-between gap-3">
        <div>
          <h3 class="text-sm font-semibold text-[#1a2332]">Registros enriquecidos completados (Pendientes de Aprobación)</h3>
          <p class="text-[11px] text-[#6b7a90] mt-0.5">Publicaciones con metadatos completos y clasificados por IA listas para su consolidación en DSpace-CRIS.</p>
        </div>
        <div class="flex flex-wrap items-center gap-2">
          <!-- Buscador de filtrado -->
          <div class="relative w-full sm:w-72">
            <Search :size="14" class="absolute left-3 top-1/2 -translate-y-1/2 text-[#6b7a90]" />
            <input
              v-model="pendingSearch"
              type="text"
              placeholder="Buscar por ID, UUID, nombre o título..."
              class="w-full pl-9 pr-8 py-1.5 text-xs border border-gray-200 rounded-lg bg-gray-50 focus:bg-white focus:outline-none focus:ring-2 focus:ring-[#00aea7]/20 focus:border-[#00aea7] transition-all"
            />
            <button
              v-if="pendingSearch"
              @click="pendingSearch = ''"
              class="absolute right-2.5 top-1/2 -translate-y-1/2 text-gray-400 hover:text-gray-600 cursor-pointer"
              title="Limpiar búsqueda"
            >
              <X :size="13" />
            </button>
          </div>
          <!-- Safe CSV Export Button -->
          <button
            @click="openCsvPreviewModal"
            :disabled="loadingCsvPreview || exporting"
            class="flex items-center gap-1.5 px-3 py-1.5 text-xs font-semibold text-white bg-emerald-600 hover:bg-emerald-700 rounded-lg shadow-sm transition-all cursor-pointer disabled:opacity-50"
            title="Previsualizar y exportar publicaciones aprobadas a CSV"
          >
            <Download :size="13" />
            <span>{{ loadingCsvPreview ? 'Cargando vista previa...' : (exporting ? 'Exportando...' : 'Exportar CSV Aprobados') }}</span>
          </button>
          <button
            @click="reprocessRejected"
            class="flex items-center gap-1.5 px-3 py-1.5 text-xs border border-teal-200 rounded-lg text-[#007a75] bg-teal-50/50 hover:bg-teal-50 cursor-pointer font-medium"
          >
            <RefreshCw :size="12" /> Re-procesar rechazados
          </button>
        </div>
      </div>

      <div class="overflow-x-auto">
        <table class="w-full">
          <thead>
            <tr class="border-b border-gray-50">
              <th
                v-for="h in ['Registro & Título', 'Metadatos Enriquecidos', 'Valor sugerido', 'Fuente', 'Confianza Enriquecimiento', 'Responsable', 'Acción']"
                :key="h"
                class="text-left px-4 py-3 text-[11px] font-semibold text-[#6b7a90] uppercase tracking-wide whitespace-nowrap"
              >
                {{ h }}
              </th>
            </tr>
          </thead>
          <tbody>
            <tr v-if="loading">
              <td colspan="7" class="text-center py-12 text-slate-500 text-xs">
                <div class="inline-block w-4 h-4 border-2 border-[#00aea7] border-t-transparent rounded-full animate-spin mr-2"></div>
                Cargando registros completados y enriquecidos para aprobación...
              </td>
            </tr>
            <tr v-else-if="filteredPendingList.length === 0">
              <td colspan="7" class="text-center py-12 text-slate-500 text-xs">
                {{ pendingSearch.trim()
                  ? `No se encontraron registros completados que coincidan con "${pendingSearch}".`
                  : 'No hay registros completados pendientes de aprobación en este momento.' }}
              </td>
            </tr>
            <template v-else>
              <tr
                v-for="(row, i) in paginatedPendingList"
                :key="row.id || i"
                class="border-b border-gray-50 hover:bg-gray-50/40 transition-colors"
              >
              <td class="px-4 py-3.5 max-w-[240px]">
                <div class="flex items-center gap-1.5">
                  <span class="text-xs font-mono font-bold text-[#1565C0]">{{ row.registro }}</span>
                  <span
                    v-if="row.uuid"
                    class="text-[9px] font-mono text-slate-500 bg-slate-100 px-1 rounded truncate max-w-[90px]"
                    :title="`UUID: ${row.uuid}`"
                  >
                    {{ row.uuid }}
                  </span>
                </div>
                <p class="text-xs font-medium text-[#1a2332] truncate mt-0.5" :title="row.title">{{ row.title }}</p>
                <div v-if="row.doi" class="mt-1">
                  <a
                    :href="formatDoiUrl(row.doi)"
                    target="_blank"
                    rel="noopener noreferrer"
                    class="inline-flex items-center gap-1 text-[11px] font-mono font-medium text-[#1565C0] hover:text-[#0d47a1] hover:underline bg-blue-50/70 hover:bg-blue-100/70 px-1.5 py-0.5 rounded border border-blue-200 transition-colors max-w-full"
                    :title="`Abrir documento oficial en doi.org: ${row.doi}`"
                  >
                    <span class="truncate">{{ row.doi }}</span>
                    <ExternalLink :size="10" class="text-blue-500 shrink-0" />
                  </a>
                </div>
              </td>
              <td class="px-4 py-3.5 max-w-[200px]">
                <div class="flex flex-wrap gap-1">
                  <span
                    v-for="(c, cIdx) in (row.camposList && row.camposList.length > 0 ? row.camposList : [row.campo])"
                    :key="cIdx"
                    class="text-[10px] font-semibold px-2 py-0.5 bg-blue-50 text-blue-700 rounded border border-blue-100 whitespace-nowrap"
                  >
                    {{ c }}
                  </span>
                </div>
              </td>
              <td class="px-4 py-3.5 text-xs text-[#1a2332] max-w-[250px]">
                <p class="truncate font-medium text-slate-700" :title="row.valor">{{ row.valor }}</p>
              </td>
              <td class="px-4 py-3.5 text-xs text-[#6b7a90] whitespace-nowrap font-medium">{{ row.fuente }}</td>
              <td class="px-4 py-3.5 whitespace-nowrap">
                <div class="flex items-center gap-2">
                  <div class="w-14 h-1.5 bg-gray-100 rounded-full overflow-hidden">
                    <div
                      class="h-full rounded-full"
                      :style="{ width: `${row.confianza ?? 0}%`, background: row.confianza >= 90 ? '#2E7D32' : '#00aea7' }"
                    />
                  </div>
                  <span
                    class="text-xs font-bold"
                    :style="{ color: row.confianza >= 90 ? '#2E7D32' : '#00aea7' }"
                  >
                    {{ row.confianza == null ? "Sin medición" : row.confianza + "%" }}
                  </span>
                </div>
              </td>
              <td class="px-4 py-3.5 text-xs text-[#6b7a90] whitespace-nowrap">{{ row.responsable }}</td>
              <td class="px-4 py-3.5 whitespace-nowrap">
                <div v-if="decisions[String(row.id || row.uuid)]" class="flex items-center gap-2">
                  <span
                    class="text-xs font-medium px-2 py-1 rounded-lg"
                    :style="{
                      background: decisions[String(row.id || row.uuid)] === 'aprobado' ? '#e8f5e9' : decisions[String(row.id || row.uuid)] === 'rechazado' ? '#ffebee' : '#e3f2fd',
                      color: decisions[String(row.id || row.uuid)] === 'aprobado' ? '#2E7D32' : decisions[String(row.id || row.uuid)] === 'rechazado' ? '#d32f2f' : '#1565C0',
                    }"
                  >
                    {{ decisions[String(row.id || row.uuid)] === 'aprobado' ? 'Aprobado' : decisions[String(row.id || row.uuid)] === 'rechazado' ? 'Rechazado' : 'Editado' }}
                  </span>
                  <button
                    v-if="decisions[String(row.id || row.uuid)] === 'rechazado'"
                    @click="delete decisions[String(row.id || row.uuid)]"
                    class="px-2 py-0.5 text-[10px] font-bold text-white bg-[#00aea7] rounded hover:opacity-90 transition-opacity cursor-pointer"
                  >
                    Re-procesar
                  </button>
                </div>
                <div v-else class="flex gap-1.5 items-center">
                  <button
                    @click="comparingRow = row"
                    class="flex items-center gap-1 px-2.5 py-1 text-[11px] font-semibold text-purple-700 bg-purple-50 hover:bg-purple-100 border border-purple-200 rounded-lg transition-colors cursor-pointer mr-0.5"
                    title="Comparar metadato original en DSpace vs enriquecimiento IA"
                  >
                    <Bot :size="13" /> Comparar
                  </button>
                  <button
                    @click="applyDecision(row, 'aprobado')"
                    class="px-2.5 py-1 text-[11px] font-medium text-white rounded-lg hover:opacity-90 cursor-pointer shadow-sm"
                    style="background: #00aea7"
                  >
                    Aprobar
                  </button>
                  <button
                    @click="openEditModal(row)"
                    class="px-2.5 py-1 text-[11px] font-medium text-[#F57C00] border border-[#F57C00]/30 rounded-lg hover:bg-[#F57C00]/5 cursor-pointer"
                  >
                    Editar
                  </button>
                  <button
                    @click="applyDecision(row, 'rechazado')"
                    class="px-2.5 py-1 text-[11px] font-medium text-[#d32f2f] border border-red-200 rounded-lg hover:bg-red-50 cursor-pointer"
                  >
                    Rechazar
                  </button>
                </div>
              </td>
            </tr>
            </template>
          </tbody>
        </table>
      </div>
      <Pagination
        v-if="filteredPendingList.length > 0"
        v-model:current-page="pendingCurrentPage"
        v-model:page-size="pendingPageSize"
        :total-items="filteredPendingList.length"
      />
    </Card>

    <!-- Historial de Resoluciones Card -->
    <Card customClass="mt-6">
      <div class="p-4 border-b border-gray-50 flex flex-col sm:flex-row sm:items-center justify-between gap-3">
        <div>
          <h3 class="text-sm font-semibold text-[#1a2332]">Historial de resoluciones (Metadatos Aprobados, Editados y Rechazados)</h3>
          <p class="text-[11px] text-[#6b7a90] mt-0.5">Registro histórico y trazabilidad de las decisiones curatoriales.</p>
        </div>
        <div class="flex flex-wrap gap-1">
          <button
            v-for="f in ['Todos', 'Aprobados', 'Editados', 'Rechazados']"
            :key="f"
            @click="filterHistory = f"
            class="px-3 py-1.5 text-xs rounded-lg font-medium transition-all cursor-pointer border"
            :style="{
              background: filterHistory === f ? '#00aea7' : '#f8fafc',
              color: filterHistory === f ? '#fff' : '#6b7a90',
              borderColor: filterHistory === f ? '#00aea7' : '#e2e8f0',
            }"
          >
            {{ f }}
          </button>
        </div>
      </div>

      <div class="overflow-x-auto">
        <table class="w-full">
          <thead>
            <tr class="border-b border-gray-50 bg-slate-50/60">
              <th
                v-for="h in ['Registro', 'Campo', 'Valor resuelto', 'Fuente', 'Responsable', 'Rol', 'Resolución', 'Fecha / Hora']"
                :key="h"
                class="text-left px-4 py-3.5 text-[11px] font-semibold text-[#6b7a90] uppercase tracking-wide whitespace-nowrap"
              >
                {{ h }}
              </th>
            </tr>
          </thead>
          <tbody>
            <tr v-if="filteredHistory.length === 0">
              <td colspan="8" class="text-center py-12 text-slate-500 text-xs">
                No hay resoluciones registradas en el historial de curaduría.
              </td>
            </tr>
            <template v-else>
              <tr
                v-for="(row, idx) in paginatedHistory"
                :key="idx"
                class="border-b border-gray-50 hover:bg-gray-50/50 transition-colors"
              >
              <td class="px-4 py-3.5 text-xs font-mono font-medium text-[#1565C0] whitespace-nowrap">{{ row.registro }}</td>
              <td class="px-4 py-3.5 whitespace-nowrap">
                <span class="text-xs font-semibold px-2.5 py-1 bg-blue-50 text-blue-700 rounded-md border border-blue-100">
                  {{ row.campo }}
                </span>
              </td>
              <td class="px-4 py-3.5 text-xs text-[#1a2332] max-w-[280px]">
                <p class="truncate font-medium">{{ row.valor }}</p>
              </td>
              <td class="px-4 py-3.5 text-xs text-slate-600 whitespace-nowrap font-semibold">{{ row.fuente }}</td>
              <td class="px-4 py-3.5 text-xs text-slate-600 whitespace-nowrap">{{ row.responsable }}</td>
              <td class="px-4 py-3.5 whitespace-nowrap">
                <span
                  :class="[
                    'text-[11px] font-semibold px-2.5 py-1 rounded-md border',
                    row.rol === 'Administrador' ? 'bg-amber-50 text-amber-700 border-amber-200' : 'bg-purple-50 text-purple-700 border-purple-200'
                  ]"
                >
                  {{ row.rol || 'Curador' }}
                </span>
              </td>
              <td class="px-4 py-3.5 whitespace-nowrap">
                <span
                  class="text-xs font-bold px-2.5 py-1 rounded-lg inline-flex items-center gap-1 shadow-sm"
                  :style="{
                    background: row.estado === 'aprobado' ? '#e8f5e9' : row.estado === 'rechazado' ? '#ffebee' : '#e3f2fd',
                    color: row.estado === 'aprobado' ? '#2E7D32' : row.estado === 'rechazado' ? '#d32f2f' : '#1565C0',
                    border: `1px solid ${row.estado === 'aprobado' ? '#c8e6c9' : row.estado === 'rechazado' ? '#ffcdd2' : '#bbdefb'}`,
                  }"
                >
                  {{ row.estado === 'aprobado' ? 'Aprobado' : row.estado === 'rechazado' ? 'Rechazado' : 'Editado' }}
                </span>
              </td>
              <td class="px-4 py-3.5 text-xs text-slate-400 whitespace-nowrap font-mono">{{ row.fecha }}</td>
            </tr>
            </template>
          </tbody>
        </table>
      </div>
      <Pagination
        v-if="filteredHistory.length > 0"
        v-model:current-page="historyCurrentPage"
        v-model:page-size="historyPageSize"
        :total-items="filteredHistory.length"
      />
    </Card>

    <!-- Modal Comparar (DSpace vs IA) -->
    <div
      v-if="comparingRow"
      class="fixed inset-0 z-50 flex items-center justify-center bg-black/50 backdrop-blur-xs p-4"
    >
      <div class="bg-white rounded-2xl shadow-2xl border border-gray-100 w-full max-w-[95vw] sm:max-w-3xl lg:max-w-4xl overflow-hidden flex flex-col max-h-[90vh]">
        <div class="px-6 py-4 border-b border-gray-100 bg-slate-50 flex items-center justify-between shrink-0">
          <div class="flex items-center gap-2">
            <Bot :size="18" class="text-purple-600" />
            <h3 class="text-sm font-bold text-slate-800">Comparación y Metadatos Propuestos — Registro {{ comparingRow.registro }}</h3>
          </div>
          <button @click="comparingRow = null" class="p-1 rounded-lg text-slate-400 hover:text-slate-600 cursor-pointer">
            <X :size="18" />
          </button>
        </div>

        <div class="p-5 sm:p-6 space-y-5 overflow-y-auto flex-1 min-h-0">
          <div>
            <h4 class="text-xs sm:text-sm font-bold text-slate-900 leading-snug">{{ comparingRow.title || 'Publicación Científica' }}</h4>
            <div class="flex items-center flex-wrap gap-2 mt-1.5 text-[11px] font-mono text-slate-500">
              <span v-if="comparingRow.doi" class="inline-flex items-center">
                <a
                  :href="formatDoiUrl(comparingRow.doi)"
                  target="_blank"
                  rel="noopener noreferrer"
                  class="inline-flex items-center gap-1 font-medium text-[#1565C0] hover:text-[#0d47a1] hover:underline bg-blue-50/70 hover:bg-blue-100/70 px-1.5 py-0.5 rounded border border-blue-200 transition-colors"
                  :title="`Abrir documento oficial en doi.org: ${comparingRow.doi}`"
                >
                  <span>{{ comparingRow.doi }}</span>
                  <ExternalLink :size="10" class="text-blue-500 shrink-0" />
                </a>
              </span>
              <span v-else class="text-slate-400">Sin DOI</span>
              <span v-if="comparingRow.uuid" class="text-slate-400">· UUID: {{ comparingRow.uuid }}</span>
              <span class="px-2 py-0.5 rounded bg-teal-50 text-teal-700 border border-teal-200 font-sans font-semibold text-[10px]">
                Fuente: {{ comparingRow.fuente }}
              </span>
            </div>
          </div>

          <!-- 1. Comparación Directa de Resumen (Original DSpace vs Propuesta Recuperada) -->
          <div class="space-y-2">
            <h5 class="text-[11px] font-bold uppercase tracking-wider text-slate-500">
              1. Comparación de Resumen (Original vs. Propuesto)
            </h5>
            <div class="grid grid-cols-1 md:grid-cols-2 gap-4">
              <div class="p-4 rounded-xl border border-gray-200 bg-gray-50/70 flex flex-col">
                <span class="text-[11px] font-bold text-gray-600 uppercase block mb-2">Resumen Original en DSpace-CRIS</span>
                <div class="text-xs text-slate-600 bg-white p-3 rounded-lg border border-gray-200 leading-relaxed font-sans max-h-48 overflow-y-auto flex-1">
                  {{ comparingRow.resumenOriginal || '[Sin resumen original en DSpace-CRIS]' }}
                </div>
              </div>
              <div class="p-4 rounded-xl border border-teal-200 bg-teal-50/50 flex flex-col">
                <span class="text-[11px] font-bold text-teal-800 uppercase block mb-2">Resumen Propuesto / Recuperado</span>
                <div class="text-xs text-slate-800 bg-white p-3 rounded-lg border border-teal-200 leading-relaxed font-sans max-h-48 overflow-y-auto flex-1">
                  <span v-if="comparingRow.abstractEnriquecido">{{ comparingRow.abstractEnriquecido }}</span>
                  <span v-else class="text-slate-400 italic">No se recuperó un resumen adicional.</span>
                </div>
              </div>
            </div>
          </div>

          <!-- 2. Metadatos Adicionales Recuperados (Separados por campo) -->
          <div class="space-y-3 pt-1">
            <h5 class="text-[11px] font-bold uppercase tracking-wider text-slate-500">
              2. Metadatos Adicionales Recuperados
            </h5>

            <!-- Palabras clave -->
            <div class="p-3.5 rounded-xl bg-slate-50 border border-slate-200/70 space-y-2">
              <span class="text-[11px] font-bold text-slate-600 uppercase block">Palabras Clave (dc.subject)</span>
              <div v-if="toArray(comparingRow.palabrasClave).length > 0" class="flex flex-wrap gap-1.5">
                <span
                  v-for="(kw, kIdx) in toArray(comparingRow.palabrasClave)"
                  :key="kIdx"
                  class="px-2.5 py-1 bg-white text-teal-800 border border-teal-200 rounded-md text-xs font-medium shadow-2xs"
                >
                  {{ kw }}
                </span>
              </div>
              <p v-else class="text-xs text-slate-400 italic">Sin palabras clave recuperadas.</p>
            </div>

            <!-- Clasificación OCDE y ODS -->
            <div class="grid grid-cols-1 md:grid-cols-2 gap-3">
              <div class="p-3.5 rounded-xl bg-purple-50/40 border border-purple-200/60 space-y-2">
                <span class="text-[11px] font-bold text-purple-900 uppercase block">Clasificación OCDE (IA)</span>
                <div v-if="toArray(comparingRow.areaOcde).length > 0" class="flex flex-wrap gap-1.5">
                  <span
                    v-for="(ocde, oIdx) in toArray(comparingRow.areaOcde)"
                    :key="oIdx"
                    class="px-2.5 py-1 bg-white text-purple-800 border border-purple-200 rounded-md text-xs font-medium"
                  >
                    {{ ocde }}
                  </span>
                </div>
                <p v-else class="text-xs text-slate-400 italic">Sin clasificación OCDE asignada.</p>
              </div>

              <div class="p-3.5 rounded-xl bg-emerald-50/40 border border-emerald-200/60 space-y-2">
                <span class="text-[11px] font-bold text-emerald-900 uppercase block">Objetivos ODS (IA)</span>
                <div v-if="toArray(comparingRow.areaOds).length > 0" class="flex flex-wrap gap-1.5">
                  <span
                    v-for="(ods, sIdx) in toArray(comparingRow.areaOds)"
                    :key="sIdx"
                    class="px-2.5 py-1 bg-white text-emerald-800 border border-emerald-200 rounded-md text-xs font-medium"
                  >
                    {{ ods }}
                  </span>
                </div>
                <p v-else class="text-xs text-slate-400 italic">Sin clasificación ODS asignada.</p>
              </div>
            </div>

            <!-- Derechos de Acceso, Licencia y Financiamiento -->
            <div class="grid grid-cols-1 sm:grid-cols-3 gap-3">
              <div class="p-3 rounded-xl bg-slate-50 border border-slate-200/70">
                <span class="text-[10px] font-bold text-slate-500 uppercase block mb-1">Derechos de Acceso (OA)</span>
                <span v-if="comparingRow.derechosAcceso" class="text-xs font-semibold text-slate-800 bg-white px-2 py-0.5 rounded border border-slate-200 inline-block">
                  {{ comparingRow.derechosAcceso }}
                </span>
                <span v-else class="text-xs text-slate-400 italic">No especificado</span>
              </div>

              <div class="p-3 rounded-xl bg-slate-50 border border-slate-200/70">
                <span class="text-[10px] font-bold text-slate-500 uppercase block mb-1">Licencia de Uso</span>
                <span v-if="comparingRow.licencia" class="text-xs font-mono font-medium text-indigo-700 break-all">
                  {{ comparingRow.licencia }}
                </span>
                <span v-else class="text-xs text-slate-400 italic">No especificada</span>
              </div>

              <div class="p-3 rounded-xl bg-slate-50 border border-slate-200/70">
                <span class="text-[10px] font-bold text-slate-500 uppercase block mb-1">Financiamiento</span>
                <div v-if="toArray(comparingRow.financiamiento).length > 0" class="space-y-1">
                  <span
                    v-for="(f, fIdx) in toArray(comparingRow.financiamiento)"
                    :key="fIdx"
                    class="text-xs font-medium text-slate-700 block break-words"
                  >
                    {{ f }}
                  </span>
                </div>
                <span v-else class="text-xs text-slate-400 italic">No especificado</span>
              </div>
            </div>
          </div>
        </div>

        <div class="px-6 py-4 border-t border-gray-100 bg-slate-50 flex justify-end gap-2">
          <button
            @click="comparingRow = null"
            class="px-4 py-2 text-xs font-semibold text-gray-600 bg-white border border-gray-200 rounded-xl hover:bg-gray-50 cursor-pointer"
          >
            Cerrar
          </button>
        </div>
      </div>
    </div>

    <!-- Modal de Previsualización de Exportación CSV -->
    <div
      v-if="csvPreviewData"
      @click.self="csvPreviewData = null"
      class="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/55 backdrop-blur-xs p-3 sm:p-6"
    >
      <div class="bg-white rounded-2xl shadow-2xl border border-gray-100 w-full max-w-[95vw] xl:max-w-7xl max-h-[90vh] flex flex-col overflow-hidden">
        <!-- Header -->
        <div class="px-6 py-4 border-b border-gray-100 bg-slate-50/80 flex items-center justify-between shrink-0 gap-3">
          <div class="flex items-center gap-3 min-w-0">
            <div class="w-9 h-9 rounded-xl bg-emerald-100 text-emerald-700 flex items-center justify-center shrink-0">
              <Download :size="18" />
            </div>
            <div class="min-w-0">
              <div class="flex items-center gap-2 flex-wrap">
                <h3 class="text-sm font-bold text-slate-800">Previsualización de Exportación CSV (Publicaciones Aprobadas)</h3>
                <span class="px-2 py-0.5 text-[10px] font-bold rounded-full bg-emerald-50 text-emerald-700 border border-emerald-200">
                  {{ csvPreviewData.total_exported }} publicación(es)
                </span>
              </div>
              <p class="text-[11px] text-slate-500">
                1 metadato por columna · Las publicaciones con resumen original conservan la columna <code class="font-mono text-slate-700">abstract_enriquecido</code> vacía.
              </p>
            </div>
          </div>
          <button
            @click="csvPreviewData = null"
            class="p-1.5 rounded-lg text-slate-400 hover:text-slate-700 hover:bg-slate-200/70 transition-colors cursor-pointer shrink-0"
          >
            <X :size="18" />
          </button>
        </div>

        <!-- Tabla de Previsualización -->
        <div class="flex-1 overflow-auto min-h-0 p-4 sm:p-5">
          <div v-if="csvPreviewData.total_exported === 0" class="py-12 text-center text-xs text-slate-500">
            No existen publicaciones en estado aprobado disponibles para exportar en este momento.
          </div>
          <div v-else class="border border-gray-200 rounded-xl overflow-x-auto">
            <table class="w-full text-left border-collapse">
              <thead>
                <tr class="bg-slate-50 border-b border-gray-200">
                  <th
                    v-for="col in csvPreviewData.columns"
                    :key="col"
                    class="px-3 py-2.5 text-[10px] font-bold uppercase tracking-wider text-slate-600 whitespace-nowrap border-r border-gray-100 last:border-r-0"
                  >
                    {{ col }}
                  </th>
                </tr>
              </thead>
              <tbody>
                <tr
                  v-for="(row, rIdx) in csvPreviewData.rows"
                  :key="rIdx"
                  class="border-b border-gray-100 hover:bg-emerald-50/20 text-[11px] align-top"
                >
                  <td class="px-3 py-2.5 font-mono text-slate-600 whitespace-nowrap border-r border-gray-100">{{ row.dspace_uuid }}</td>
                  <td class="px-3 py-2.5 font-medium text-slate-800 min-w-[200px] max-w-[260px] border-r border-gray-100">
                    <p class="line-clamp-3" :title="row.titulo">{{ row.titulo }}</p>
                  </td>
                  <td class="px-3 py-2.5 font-mono text-blue-700 whitespace-nowrap border-r border-gray-100">{{ row.doi || '—' }}</td>
                  <td class="px-3 py-2.5 min-w-[200px] max-w-[280px] border-r border-gray-100">
                    <span
                      v-if="row._has_original_abstract"
                      class="inline-block px-2 py-0.5 rounded bg-amber-50 text-amber-700 border border-amber-200 text-[10px] font-medium"
                      title="La publicación ya posee un abstract original en DSpace, por lo que este campo se exportará vacío"
                    >
                      (Vacío — mantiene resumen original)
                    </span>
                    <p v-else-if="row.abstract_enriquecido" class="text-slate-700 line-clamp-3" :title="row.abstract_enriquecido">
                      {{ row.abstract_enriquecido }}
                    </p>
                    <span v-else class="text-slate-400 italic">—</span>
                  </td>
                  <td class="px-3 py-2.5 min-w-[160px] max-w-[220px] text-slate-700 border-r border-gray-100">
                    <p class="line-clamp-3" :title="row.palabras_clave">{{ row.palabras_clave || '—' }}</p>
                  </td>
                  <td class="px-3 py-2.5 min-w-[150px] max-w-[200px] text-purple-800 border-r border-gray-100">
                    <p class="line-clamp-3" :title="row.area_ocde">{{ row.area_ocde || '—' }}</p>
                  </td>
                  <td class="px-3 py-2.5 min-w-[150px] max-w-[200px] text-emerald-800 border-r border-gray-100">
                    <p class="line-clamp-3" :title="row.area_ods">{{ row.area_ods || '—' }}</p>
                  </td>
                  <td class="px-3 py-2.5 whitespace-nowrap text-slate-700 border-r border-gray-100">{{ row.derechos_acceso || '—' }}</td>
                  <td class="px-3 py-2.5 max-w-[180px] text-slate-600 border-r border-gray-100 truncate" :title="row.licencia">{{ row.licencia || '—' }}</td>
                  <td class="px-3 py-2.5 min-w-[140px] max-w-[200px] text-slate-700 border-r border-gray-100">
                    <p class="line-clamp-2" :title="row.fuente_financiamiento">{{ row.fuente_financiamiento || '—' }}</p>
                  </td>
                  <td class="px-3 py-2.5 whitespace-nowrap text-slate-600">{{ row.fuente_enriquecimiento || '—' }}</td>
                </tr>
              </tbody>
            </table>
          </div>
        </div>

        <!-- Footer -->
        <div class="px-6 py-4 border-t border-gray-100 bg-slate-50/90 flex items-center justify-between flex-wrap gap-2 shrink-0">
          <span class="text-[11px] text-slate-500">
            Al descargar se registrará automáticamente el evento <strong>Exportar CSV</strong> en Auditoría.
          </span>
          <div class="flex items-center gap-2 ml-auto">
            <button
              @click="csvPreviewData = null"
              class="px-4 py-2 text-xs font-semibold text-gray-600 bg-white border border-gray-200 rounded-xl hover:bg-gray-50 cursor-pointer"
            >
              Cancelar
            </button>
            <button
              @click="exportSafeCSV"
              :disabled="exporting || csvPreviewData.total_exported === 0"
              class="flex items-center gap-1.5 px-4 py-2 text-xs font-semibold text-white bg-emerald-600 hover:bg-emerald-700 rounded-xl shadow-sm transition-all cursor-pointer disabled:opacity-50"
            >
              <Download :size="13" />
              <span>{{ exporting ? 'Descargando...' : `Confirmar y Descargar CSV (${csvPreviewData.total_exported})` }}</span>
            </button>
          </div>
        </div>
      </div>
    </div>
    <!-- Modal de Edición de Metadatos Recuperados -->
    <div
      v-if="editingRow"
      @click.self="editingRow = null"
      class="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/55 backdrop-blur-xs p-3 sm:p-6"
    >
      <div class="bg-white rounded-2xl shadow-2xl border border-gray-100 w-full max-w-[95vw] sm:max-w-2xl lg:max-w-3xl max-h-[90vh] flex flex-col overflow-hidden">
        <!-- Header -->
        <div class="px-6 py-4 border-b border-gray-100 bg-slate-50/80 flex items-center justify-between shrink-0 gap-3">
          <div class="flex items-center gap-3 min-w-0">
            <div class="w-9 h-9 rounded-xl bg-amber-100 text-amber-700 flex items-center justify-center shrink-0">
              <Edit3 :size="18" />
            </div>
            <div class="min-w-0">
              <h3 class="text-sm font-bold text-slate-800">Editar Metadatos Recuperados</h3>
              <p class="text-[11px] text-slate-500 truncate">{{ editingRow.registro }} · {{ editingRow.title }}</p>
            </div>
          </div>
          <button
            @click="editingRow = null"
            class="p-1.5 rounded-lg text-slate-400 hover:text-slate-700 hover:bg-slate-200/70 transition-colors cursor-pointer shrink-0"
          >
            <X :size="18" />
          </button>
        </div>

        <!-- Formulario -->
        <form @submit.prevent="saveEditedMetadata(true)" class="flex-1 overflow-y-auto min-h-0 p-5 sm:p-6 space-y-4">
          <div class="grid grid-cols-1 sm:grid-cols-2 gap-4">
            <div>
              <label class="text-xs font-semibold text-slate-700 block mb-1">DOI de la Publicación</label>
              <input
                type="text"
                v-model="editForm.doi"
                :disabled="!canEditField('dc.identifier.doi')"
                placeholder="Ej: 10.1016/j.example.2024.01.001"
                class="w-full px-3 py-2 text-xs font-mono border border-gray-200 rounded-lg focus:outline-none focus:ring-2 focus:ring-[#00aea7]/20 focus:border-[#00aea7]"
              />
            </div>
            <div>
              <label class="text-xs font-semibold text-slate-700 block mb-1">Derechos de Acceso (OA)</label>
              <input
                type="text"
                list="oa-status-options"
                v-model="editForm.derechos_acceso"
                :disabled="!canEditField('dc.rights.accessRights')"
                placeholder="Ej: Gold, Green, Hybrid, Bronze, Closed"
                class="w-full px-3 py-2 text-xs border border-gray-200 rounded-lg focus:outline-none focus:ring-2 focus:ring-[#00aea7]/20 focus:border-[#00aea7]"
              />
              <datalist id="oa-status-options">
                <option value="Gold" />
                <option value="Green" />
                <option value="Hybrid" />
                <option value="Bronze" />
                <option value="Closed" />
              </datalist>
            </div>
          </div>

          <div>
            <label class="text-xs font-semibold text-slate-700 block mb-1">Resumen / Abstract Recuperado (dc.description.abstract)</label>
            <textarea
              v-model="editForm.abstract_enriquecido"
                :disabled="!canEditField('dc.description.abstract')"
              rows="4"
              placeholder="Ingrese o corrija el resumen recuperado..."
              class="w-full px-3 py-2 text-xs border border-gray-200 rounded-lg leading-relaxed focus:outline-none focus:ring-2 focus:ring-[#00aea7]/20 focus:border-[#00aea7]"
            />
          </div>

          <div>
            <label class="text-xs font-semibold text-slate-700 block mb-1">
              Palabras Clave (dc.subject)
              <span class="text-[10px] font-normal text-slate-400 ml-1">(separadas por coma)</span>
            </label>
            <textarea
              v-model="editForm.palabras_clave"
                :disabled="!canEditField('dc.subject')"
              rows="2"
              placeholder="Ej: Inteligencia Artificial, Repositorios Institucionales, Ciencia Abierta"
              class="w-full px-3 py-2 text-xs border border-gray-200 rounded-lg focus:outline-none focus:ring-2 focus:ring-[#00aea7]/20 focus:border-[#00aea7]"
            />
          </div>

          <div class="grid grid-cols-1 sm:grid-cols-2 gap-4">
            <div>
              <label class="text-xs font-semibold text-slate-700 block mb-1">Licencia de Uso</label>
              <input
                type="text"
                v-model="editForm.licencia"
                :disabled="!canEditField('dc.rights.uri')"
                placeholder="Ej: CC-BY o URL de licencia"
                class="w-full px-3 py-2 text-xs font-mono border border-gray-200 rounded-lg focus:outline-none focus:ring-2 focus:ring-[#00aea7]/20 focus:border-[#00aea7]"
              />
            </div>
            <div>
              <label class="text-xs font-semibold text-slate-700 block mb-1">
                Fuente de Financiamiento
                <span class="text-[10px] font-normal text-slate-400 ml-1">(separadas por coma)</span>
              </label>
              <input
                type="text"
                v-model="editForm.fuente_financiamiento"
                :disabled="!canEditField('dc.description.sponsorship')"
                placeholder="Ej: ANID, FONDECYT"
                class="w-full px-3 py-2 text-xs border border-gray-200 rounded-lg focus:outline-none focus:ring-2 focus:ring-[#00aea7]/20 focus:border-[#00aea7]"
              />
            </div>
          </div>

          <!-- Clasificaciones controladas -->
          <div class="p-4 rounded-xl border border-slate-200 space-y-3">
            <h4 class="text-xs font-bold text-slate-700">Clasificaciones temáticas</h4>
            <p class="text-[11px] text-slate-500">Seleccione hasta dos códigos por clasificación, en orden de prioridad. Deje vacío si no corresponde.</p>
            <p v-if="catalogLoading" class="text-xs text-slate-500">Cargando catálogo...</p>
            <p v-if="catalogError" role="alert" class="text-xs text-red-600">{{ catalogError }} <button type="button" class="underline" @click="loadCatalog">Reintentar</button></p>
            <div class="grid grid-cols-1 md:grid-cols-2 gap-3">
              <div v-for="scheme in ['OCDE', 'ODS'] as const" :key="scheme" class="space-y-2 p-3 rounded-lg border border-slate-200">
                <p class="text-xs font-semibold text-slate-700">{{ scheme }}</p>
                <template v-if="canEditField(scheme === 'OCDE' ? 'area_ocde' : 'area_ods')">
                  <label v-for="idx in [0, 1]" :key="idx" class="block text-[11px] text-slate-600">
                    Prioridad {{ idx + 1 }}
                    <select v-model="categorySelection[scheme][idx]" :disabled="catalogLoading || !!catalogError"
                      class="w-full mt-1 px-2 py-2 text-xs border border-gray-200 rounded-lg disabled:bg-slate-100">
                      <option value="">Sin asignar</option>
                      <option v-if="categorySelection[scheme][idx] && !categoryCatalog[scheme].some(c => c.code === categorySelection[scheme][idx])" :value="categorySelection[scheme][idx]">{{ categorySelection[scheme][idx] }} (valor anterior)</option>
                      <option v-for="cat in categoryCatalog[scheme]" :key="cat.code" :value="cat.code">{{ cat.code }} — {{ cat.name }}</option>
                    </select>
                  </label>
                </template>
                <p v-else class="text-xs text-slate-500">Campo existente en DSpace o no editable. {{ toArray(scheme === 'OCDE' ? editingRow.areaOcde : editingRow.areaOds).join(' / ') }}</p>
              </div>
            </div>
          </div>

          <!-- Footer dentro del form -->
          <div class="pt-4 border-t border-gray-100 flex items-center justify-end gap-2">
            <button
              type="button"
              @click="editingRow = null"
              class="px-4 py-2 text-xs font-semibold text-gray-600 bg-white border border-gray-200 rounded-xl hover:bg-gray-50 cursor-pointer"
            >
              Cancelar
            </button>
            <button type="button" :disabled="savingEdit" @click="saveEditedMetadata(false)"
              class="px-4 py-2 text-xs font-semibold text-[#007e79] bg-white border border-[#00aea7] rounded-xl disabled:opacity-50">Guardar sin aprobar</button>
            <button
              type="submit"
              :disabled="savingEdit"
              class="flex items-center gap-1.5 px-4 py-2 text-xs font-semibold text-white bg-[#00aea7] hover:bg-[#009b95] rounded-xl shadow-sm transition-all cursor-pointer disabled:opacity-50"
            >
              <Check :size="14" />
              <span>{{ savingEdit ? 'Guardando...' : 'Guardar Cambios y Aprobar' }}</span>
            </button>
          </div>
        </form>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { ref, computed, watch, onMounted } from 'vue'
import { Bot, RefreshCw, Download, X, ExternalLink, Search, Edit3, Check } from 'lucide-vue-next'
import Card from '../components/common/Card.vue'
import SectionHeader from '../components/common/SectionHeader.vue'
import Pagination from '../components/common/Pagination.vue'
import { proposalService } from '../services/proposalService'
import { auditService } from '../services/auditService'
import { authService } from '../services/authService'

const decisions = ref<Record<string, string>>({})
const comparingRow = ref<any | null>(null)
const editingRow = ref<any | null>(null)
const savingEdit = ref(false)
type ClassificationScheme = 'OCDE' | 'ODS'
const categoryCatalog = ref<Record<ClassificationScheme, Array<{code: string; name: string}>>>({ OCDE: [], ODS: [] })
const categorySelection = ref<Record<ClassificationScheme, string[]>>({ OCDE: ['', ''], ODS: ['', ''] })
const initialCategories = ref<Record<ClassificationScheme, string[]>>({ OCDE: [], ODS: [] })
const catalogLoading = ref(false)
const catalogError = ref('')
const loadCatalog = async () => {
  catalogLoading.value = true
  catalogError.value = ''
  try { categoryCatalog.value = await proposalService.getCurationCatalog() }
  catch { catalogError.value = 'No fue posible cargar el catálogo. Puede guardar otros campos sin cambiar las clasificaciones.' }
  finally { catalogLoading.value = false }
}
const canEditField = (field: string) => (editingRow.value?.editableFields || []).includes(field)
const initialEditForm = ref<Record<string, string>>({})
const editForm = ref({
  doi: '',
  abstract_enriquecido: '',
  palabras_clave: '',
  derechos_acceso: '',
  licencia: '',
  fuente_financiamiento: ''
})
const pendingSearch = ref('')
const filterHistory = ref('Todos')
const exporting = ref(false)
const loadingCsvPreview = ref(false)
const csvPreviewData = ref<{
  total_exported: number
  columns: string[]
  rows: Array<Record<string, any>>
} | null>(null)
const loading = ref(true)

const pendingCurrentPage = ref(1)
const pendingPageSize = ref(15)

const historyCurrentPage = ref(1)
const historyPageSize = ref(15)

watch(pendingSearch, () => {
  pendingCurrentPage.value = 1
})

watch(filterHistory, () => {
  historyCurrentPage.value = 1
})

const formatDoiUrl = (doi?: string): string => {
  if (!doi) return '#'
  const clean = doi.trim().replace(/^https?:\/\/(dx\.)?doi\.org\//i, '')
  return `https://doi.org/${clean}`
}

const countPendientes = ref(0)
const countAprobados = ref(0)
const countRechazados = ref(0)
const countEditados = ref(0)

const counters = computed(() => [
  { label: 'Pendientes', value: countPendientes.value.toLocaleString('es-CL'), color: '#F57C00', bg: '#fff3e0' },
  { label: 'Aprobados', value: countAprobados.value.toLocaleString('es-CL'), color: '#2E7D32', bg: '#e8f5e9' },
  { label: 'Rechazados', value: countRechazados.value.toLocaleString('es-CL'), color: '#d32f2f' },
  { label: 'Editados', value: countEditados.value.toLocaleString('es-CL'), color: '#1565C0' },
])

const canVerifyExport = computed(() => ['Admin', 'Administrador'].includes(authService.getStoredUser()?.role || ''))
const exportedRows = ref<any[]>([])
const exportedBatches = computed(() => [...new Set<string>(exportedRows.value.map(r => r.batch_filename).filter(Boolean))])
const verificationBusy = ref(false)
const pendingList = ref<any[]>([])
const history = ref<any[]>([])
const realProposals = ref<any[]>([])

const loadRealData = async () => {
  loading.value = true
  try {
    const [queueRes, proposals, auditLogs] = await Promise.all([
      proposalService.getAllQueue('ENRIQUECIDO,EXPORTADO,SINCRONIZADO_DSPACE,COMPLETO,RECHAZADO').then(items => ({ items })),
      proposalService.listProposals(),
      canVerifyExport.value ? auditService.getAuditLogs() : Promise.resolve([])
    ])
    realProposals.value = proposals
    exportedRows.value = (queueRes.items || []).filter(it => it.estado_v4 === "Exportada" && it.batch_filename)

    // Limpiar caché obsoleta en localStorage para evitar falsas aprobaciones por dspace_uuid
    try {
      localStorage.removeItem('curator_resolved_records')
    } catch {}

    // Mapa de la última resolución curatorial registrada en MS3 por id de propuesta
    const resolvedAuditMap = new Map<string, 'aprobado' | 'rechazado' | 'editado'>()
    for (const log of auditLogs || []) {
      const act = (log.action || '').toLowerCase()
      const rawId = String(log.item_id || '').trim()
      if (!rawId || resolvedAuditMap.has(rawId)) continue
      if (act.includes('aprob')) resolvedAuditMap.set(rawId, 'aprobado')
      else if (act.includes('rechaz')) resolvedAuditMap.set(rawId, 'rechazado')
      else if (act.includes('edit') || act.includes('modif')) resolvedAuditMap.set(rawId, 'editado')
    }

    const pendingItems: any[] = []
    const resolvedQueueHistory: any[] = []

    // 1. Priorizar publicaciones reales de la cola en BD (el estado en BD es la única fuente de verdad)
    if (queueRes?.items && queueRes.items.length > 0) {
      for (const it of queueRes.items) {
        const recMeta = it.metadatos_recuperados || {}

        // Identificar los campos efectivamente enriquecidos
        const campos: string[] = []
        if (it.abstract_enriquecido || recMeta.abstract) campos.push('Resumen')
        if ((Array.isArray(it.palabras_clave) && it.palabras_clave.length > 0) || (Array.isArray(recMeta.keywords) && recMeta.keywords.length > 0)) campos.push('Palabras clave')
        if (it.area_ocde || recMeta.area_ocde) campos.push('Área OCDE')
        if (it.area_ods || recMeta.area_ods) campos.push('Área ODS')
        if (it.derechos_acceso || recMeta.access_rights) campos.push('Derechos de acceso')
        if (it.fuente_financiamiento || recMeta.funding) campos.push('Financiamiento')
        if (it.licencia || recMeta.license) campos.push('Licencia')

        const campoLabel = campos.length > 0 ? campos.join(', ') : (it.tipo_falencia || 'Metadatos enriquecidos')

        let preview = ''
        if (it.abstract_enriquecido) {
          preview = it.abstract_enriquecido
        } else if (Array.isArray(it.palabras_clave) && it.palabras_clave.length > 0) {
          preview = `Keywords: ${it.palabras_clave.join(', ')}`
        } else if (it.area_ocde) {
          preview = `Área OCDE: ${typeof it.area_ocde === 'object' ? JSON.stringify(it.area_ocde) : it.area_ocde}`
        } else {
          preview = 'Metadatos consolidados y validados por el motor de enriquecimiento'
        }

        const score = recMeta.max_score ?? recMeta.match_score
        const confianza = score == null ? null : Math.round(Number(score) * 100)

        const mappedRecord = {
          fullId: it.id,
          id: it.id,
          uuid: it.dspace_uuid,
          title: it.titulo || it.title || `Publicación #${it.id}`,
          doi: it.doi || recMeta.doi || '',
          registro: `#${String(it.id || '').substring(0, 8)}`,
          campo: campoLabel,
          camposList: campos,
          valor: preview,
          fuente: it.fuente_enriquecimiento || recMeta.best_source || (recMeta.sources ? (Array.isArray(recMeta.sources) ? recMeta.sources.join(', ') : recMeta.sources) : 'Agente IA / Fuentes Académicas'),
          confianza,
          responsable: 'Curador VRIIC',
          rol: 'Curador',
          resumenOriginal: it.resumen_original || '[Campo incompleto / Sin resumen original]',
          abstractEnriquecido: it.abstract_enriquecido,
          palabrasClave: it.palabras_clave,
          areaOcde: it.area_ocde,
          areaOds: it.area_ods,
          categoryCodes: it.category_codes || { OCDE: [], ODS: [] },
          editableFields: it.editable_fields || [],
          financiamiento: it.fuente_financiamiento,
          derechosAcceso: it.derechos_acceso,
          licencia: it.licencia || recMeta.license || '',
          estadoActual: it.estado
        }

        const estadoUI = String(it.estado || '').toUpperCase()
        const estadoV4 = String(it.estado_v4 || '')
        const isBackendApproved =
          estadoUI === 'COMPLETO' ||
          estadoUI === 'EXPORTADO' ||
          estadoUI === 'SINCRONIZADO_DSPACE' ||
          estadoV4 === 'Aprobada' ||
          estadoV4 === 'Exportada' ||
          estadoV4 === 'Cerrada'

        if (estadoUI === 'RECHAZADO') {
          resolvedQueueHistory.push({
            registro: `#${String(it.id || '').substring(0, 8)}`, campo: campoLabel,
            valor: preview, fuente: it.fuente_enriquecimiento || 'Fuentes académicas',
            responsable: 'Curador VRIIC', rol: 'Curador', estado: 'rechazado',
            fecha: it.updated_at ? new Date(it.updated_at).toLocaleDateString('es-CL') : 'Sin fecha'
          })
          continue
        }
        if (isBackendApproved) {
          const updDate = it.updated_at ? new Date(it.updated_at) : new Date()
          const auditKind = resolvedAuditMap.get(String(it.id))
          const finalState = it.is_edited_by_curator || auditKind === 'editado' ? 'editado' : 'aprobado'
          resolvedQueueHistory.push({
            registro: `#${String(it.id || '').substring(0, 8)}`,
            campo: campoLabel,
            valor: preview,
            fuente: it.fuente_enriquecimiento || 'Motor IA / OpenAlex',
            responsable: 'Curador VRIIC',
            rol: 'Curador',
            estado: finalState,
            fecha: updDate.toLocaleDateString('es-CL', { day: '2-digit', month: 'short', hour: '2-digit', minute: '2-digit' })
          })
        } else {
          // Registros en estado 'ENRIQUECIDO' (En_revision) esperando aprobación manual
          pendingItems.push(mappedRecord)
        }
      }
    }

    pendingList.value = pendingItems

    // Historial real de auditoría: filtrar estrictamente acciones de resolución curatorial
    const auditHistory = (auditLogs || [])
      .filter((log: any) => {
        const act = String(log.action || '').toLowerCase()
        return act.includes('aprob') || act.includes('rechaz') || act.includes('edit') || act.includes('modif')
      })
      .map((log: any) => {
        const act = String(log.action || '').toLowerCase()
        const state = act.includes('aprob') ? 'aprobado' : act.includes('rechaz') ? 'rechazado' : 'editado'
        const d = log.timestamp ? new Date(log.timestamp) : new Date()

        return {
          registro: `#${String(log.item_id || '').substring(0, 8)}`,
          campo: 'Metadatos Consolidados',
          valor: typeof log.new_value === 'string' ? log.new_value : (log.new_value?.valor || log.new_value?.titulo || JSON.stringify(log.new_value || log.previous_value || 'Resuelto')),
          fuente: 'MS3 Auditoría',
          responsable: log.user_name || 'Curador VRIIC',
          rol: log.role || 'Curador',
          estado: state,
          fecha: d.toLocaleDateString('es-CL', { day: '2-digit', month: 'short', hour: '2-digit', minute: '2-digit' })
        }
      })

    // Consolidar historial sin duplicados (resoluciones de cola sincronizada + logs de auditoría)
    const seenHist = new Set<string>()
    const finalHistory: any[] = []
    for (const item of [...resolvedQueueHistory, ...auditHistory]) {
      const key = `${item.registro}-${item.estado}`
      if (!seenHist.has(key)) {
        seenHist.add(key)
        finalHistory.push(item)
      }
    }
    history.value = finalHistory

    // Contadores en tiempo real
    countPendientes.value = pendingList.value.length
    countAprobados.value = history.value.filter(h => h.estado === 'aprobado').length
    countRechazados.value = history.value.filter(h => h.estado === 'rechazado').length
    countEditados.value = history.value.filter(h => h.estado === 'editado').length
  } catch (err) {
    console.error('Error cargando registros enriquecidos para aprobación:', err)
  } finally {
    loading.value = false
  }
}

onMounted(() => {
  loadRealData()
})

const filteredHistory = computed(() => {
  if (filterHistory.value === 'Todos') return history.value
  if (filterHistory.value === 'Aprobados') return history.value.filter(r => r.estado === 'aprobado')
  if (filterHistory.value === 'Editados') return history.value.filter(r => r.estado === 'editado')
  if (filterHistory.value === 'Rechazados') return history.value.filter(r => r.estado === 'rechazado')
  return history.value
})

const filteredPendingList = computed(() => {
  const q = pendingSearch.value.trim().toLowerCase()
  if (!q) return pendingList.value
  return pendingList.value.filter((r) => {
    const idStr = String(r.id || '').toLowerCase()
    const fullIdStr = String(r.fullId || '').toLowerCase()
    const regStr = String(r.registro || '').toLowerCase()
    const uuidStr = String(r.uuid || '').toLowerCase()
    const titleStr = String(r.title || '').toLowerCase()
    const respStr = String(r.responsable || '').toLowerCase()
    const fuenteStr = String(r.fuente || '').toLowerCase()
    const doiStr = String(r.doi || '').toLowerCase()
    return (
      idStr.includes(q) ||
      fullIdStr.includes(q) ||
      regStr.includes(q) ||
      uuidStr.includes(q) ||
      titleStr.includes(q) ||
      respStr.includes(q) ||
      fuenteStr.includes(q) ||
      doiStr.includes(q)
    )
  })
})

const paginatedPendingList = computed(() => {
  const start = (pendingCurrentPage.value - 1) * pendingPageSize.value
  return filteredPendingList.value.slice(start, start + pendingPageSize.value)
})

const paginatedHistory = computed(() => {
  const start = (historyCurrentPage.value - 1) * historyPageSize.value
  return filteredHistory.value.slice(start, start + historyPageSize.value)
})

const applyDecision = async (row: any, decision: 'aprobado' | 'rechazado') => {
  if (!row) return
  const recordKey = String(row.id || row.uuid || '')

  if (row?.id) {
    try {
      const storedUser = authService.getStoredUser()
      if (decision === 'aprobado') {
        await proposalService.approveQueueItem(row.id, storedUser?.id)
      } else {
        await proposalService.rejectQueueItem(row.id, 'Rechazado en sección de aprobación', storedUser?.id)
      }
    } catch (err) {
      console.warn('Error registrando decisión en backend:', err)
    }
  }

  decisions.value[recordKey] = decision
  if (decision === 'aprobado') countAprobados.value++
  if (decision === 'rechazado') countRechazados.value++
  countPendientes.value = Math.max(0, countPendientes.value - 1)

  // Remover de la tabla de pendientes tras breve retroalimentación visual e integrar al historial
  setTimeout(() => {
    const currentIdx = pendingList.value.findIndex(p => p.id === row.id)
    if (currentIdx !== -1) {
      const [resolved] = pendingList.value.splice(currentIdx, 1)
      delete decisions.value[recordKey]
      history.value.unshift({
        registro: resolved.registro,
        campo: resolved.campo,
        valor: resolved.valor,
        fuente: resolved.fuente,
        responsable: 'Curador VRIIC',
        rol: 'Curador',
        estado: decision,
        fecha: 'Justo ahora'
      })
    }
  }, 400)
}

const toArray = (val: any): string[] => {
  if (!val) return []
  if (Array.isArray(val)) return val.filter(Boolean).map((v) => String(v).trim())
  if (typeof val === 'string') {
    const trimmed = val.trim()
    if (!trimmed || trimmed === '[]' || trimmed === 'null') return []
    try {
      const parsed = JSON.parse(trimmed)
      if (Array.isArray(parsed)) return parsed.filter(Boolean).map((v) => String(v).trim())
    } catch {}
    return [trimmed]
  }
  return [String(val)]
}

const openEditModal = (row: any) => {
  editingRow.value = row
  editForm.value = {
    doi: row.doi || '',
    abstract_enriquecido: row.abstractEnriquecido || '',
    palabras_clave: toArray(row.palabrasClave).join(', '),
    derechos_acceso: row.derechosAcceso || '',
    licencia: row.licencia || '',
    fuente_financiamiento: toArray(row.financiamiento).join(', ')
  }
  initialEditForm.value = { ...editForm.value }
  const ocde = toArray(row.categoryCodes?.OCDE)
  const ods = toArray(row.categoryCodes?.ODS)
  initialCategories.value = { OCDE: [...ocde], ODS: [...ods] }
  categorySelection.value = { OCDE: [ocde[0] || '', ocde[1] || ''], ODS: [ods[0] || '', ods[1] || ''] }
  void loadCatalog()
  const recordKey = String(row.id || row.uuid || '')
  if (recordKey) {
    proposalService.openQueueItem(recordKey).catch(() => {})
  }
}

const saveEditedMetadata = async (approve: boolean) => {
  if (!editingRow.value) return
  const row = editingRow.value
  savingEdit.value = true

  try {
    const changes: Record<string, string | string[] | boolean> = { approve }
    const fieldMap = {
      doi: 'dc.identifier.doi', abstract_enriquecido: 'dc.description.abstract', palabras_clave: 'dc.subject',
      derechos_acceso: 'dc.rights.accessRights', licencia: 'dc.rights.uri', fuente_financiamiento: 'dc.description.sponsorship'
    } as const
    for (const key of Object.keys(fieldMap) as Array<keyof typeof fieldMap>) {
      if (canEditField(fieldMap[key]) && editForm.value[key] !== initialEditForm.value[key]) changes[key] = editForm.value[key]
    }
    for (const scheme of ['OCDE', 'ODS'] as const) {
      const field = scheme === 'OCDE' ? 'area_ocde' : 'area_ods'
      if (!canEditField(field)) continue
      const selected = categorySelection.value[scheme].filter(Boolean)
      if (JSON.stringify(selected) === JSON.stringify(initialCategories.value[scheme])) continue
      if (catalogLoading.value || catalogError.value || new Set(selected).size !== selected.length || (categorySelection.value[scheme][1] && !categorySelection.value[scheme][0]) || selected.some(code => !categoryCatalog.value[scheme].some(c => c.code === code))) {
        throw new Error(`Seleccione códigos válidos y distintos de ${scheme}, en orden de prioridad.`)
      }
      changes[field] = selected
    }
    if (!approve && Object.keys(changes).length === 1) throw new Error("No hay cambios para guardar.")
    await proposalService.editQueueItem(row.id, changes)
    // Refresh from the authoritative proposal and state, including reconciled fields.
    editingRow.value = null
    await loadRealData()

  } catch (err: any) {
    alert(`Error al guardar los cambios del registro #${row.id}: ${err?.response?.data?.detail || err.message || err}`)
  } finally {
    savingEdit.value = false
  }
}

const reprocessRejected = async () => {
  if (!confirm('Crear una nueva versión de las publicaciones rechazadas para la próxima campaña?')) return
  try {
    const rows = await proposalService.getAllQueue('RECHAZADO')
    const latest = new Map<string, any>()
    for (const row of rows) latest.set(row.dspace_uuid, row)
    let count = 0, failed = 0
    for (const row of latest.values()) {
      try { await proposalService.requeueQueueItem(row.id); count++ } catch { failed++ }
    }
    alert(`Se reencolaron ${count} publicaciones; ${failed} no reencoladas. Ejecute la campaña para procesarlas.`)
    await loadRealData()
  } catch (err: any) {
    alert(err?.response?.data?.detail || err.message)
  }
}

const checkBatch = async (filename: string) => {
  verificationBusy.value = true
  try {
    const result = await proposalService.preImportCheck(filename)
    for (const batch of result.clean_batches || []) downloadBatch(batch.csv_content, batch.batch_filename)
    alert(result.clean_batches?.length ? 'Comprobación realizada. Utilice únicamente los archivos recién descargados.' : 'No quedan campos válidos para importar en este lote.')
    await loadRealData()
  } catch (err: any) { alert(err?.response?.data?.detail || err.message) }
  finally { verificationBusy.value = false }
}

const verifyBatch = async (filename: string) => {
  verificationBusy.value = true
  try {
    const result = await proposalService.verifyBatch(filename)
    const errors = result.results.filter((r: any) => r.result === 'ERROR_VERIFICACION').length
    alert(`Verificación del lote: ${result.closed} cerradas, ${result.total - result.closed} sin cierre completo (${errors} errores de consulta/estado).`)
    await loadRealData()
  } catch (err: any) { alert(err?.response?.data?.detail || err.message) }
  finally { verificationBusy.value = false }
}

const openCsvPreviewModal = async () => {
  loadingCsvPreview.value = true
  try {
    const preview = await proposalService.previewApprovedQueueCSV()
    csvPreviewData.value = {
      total_exported: preview.total_exported || 0,
      columns: preview.columns || [],
      rows: preview.rows || []
    }
  } catch (err: any) {
    alert(`Error cargando previsualización CSV: ${err?.response?.data?.detail || err.message || err}`)
  } finally {
    loadingCsvPreview.value = false
  }
}

const downloadBatch = (content: string, filename: string) => {
  const url = URL.createObjectURL(new Blob([content], { type: 'text/csv;charset=utf-8;' }))
  const link = document.createElement('a')
  link.href = url
  link.download = filename
  document.body.appendChild(link)
  link.click()
  link.remove()
  URL.revokeObjectURL(url)
}

const exportSafeCSV = async () => {
  exporting.value = true
  try {
    const storedUser = authService.getStoredUser()
    const result = await proposalService.exportApprovedQueueCSV({
      user_id: storedUser?.id,
      user_name: storedUser?.fullName || storedUser?.name || 'Curador VRIIC',
      user_email: storedUser?.email || ''
    })

    if (!result || result.total_exported === 0) {
      alert('No existen publicaciones aprobadas disponibles para exportar en este momento. La acción quedó registrada en Auditoría.')
      csvPreviewData.value = null
      return
    }

    for (const batch of result.batches) {
      downloadBatch(batch.csv_content, batch.batch_filename)
    }
    csvPreviewData.value = null
    alert(`Exportación completada: ${result.total_exported} publicaciones en ${result.batches.length} lotes. Compruebe los lotes antes de importarlos en DSpace.`)
    await loadRealData()
  } catch (err: any) {
    alert(`Error al exportar CSV de publicaciones aprobadas: ${err?.response?.data?.detail || err.message || err}`)
  } finally {
    exporting.value = false
  }
}
</script>

