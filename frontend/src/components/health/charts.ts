import {
  ArcElement,
  BarController,
  BarElement,
  CategoryScale,
  Chart,
  DoughnutController,
  Legend,
  LinearScale,
  LineController,
  LineElement,
  PointElement,
  Tooltip,
} from 'chart.js';
import { clearChildren, el } from '../../dom';
import {
  kgToLbs,
  kmToMiles,
  state,
  type MacroTotals,
  type MetricTrend,
  type ResourceState,
  type WorkoutDailyBucket,
  type WorkoutSummary,
} from '../../state';

Chart.register(
  LineController,
  BarController,
  DoughnutController,
  CategoryScale,
  LinearScale,
  PointElement,
  LineElement,
  BarElement,
  ArcElement,
  Tooltip,
  Legend
);

const chartRegistry = new Map<string, Chart>();

const HUD_COLORS = {
  ice: '#e3eeec',
  slate: '#bdd6dd',
  steel: '#929599',
  olive: '#899d8b',
  accent: '#b5cecc',
  grid: 'rgba(193, 209, 207, 0.08)',
  protein: '#899d8b',
  carbs: '#8fa8a6',
  fat: '#c9b37e',
  bar: 'rgba(181, 206, 204, 0.65)',
  barBorder: '#b5cecc',
};

export function destroyChart(key: string): void {
  const existing = chartRegistry.get(key);
  if (existing) {
    existing.destroy();
    chartRegistry.delete(key);
  }
}

export function destroyAllCharts(): void {
  for (const chart of chartRegistry.values()) {
    chart.destroy();
  }
  chartRegistry.clear();
}

function renderChartStatusBox(
  container: HTMLElement,
  mode: 'loading' | 'no-data' | 'error',
  message: string,
  onRetry?: () => void
): void {
  clearChildren(container);
  const box = el('div', { className: `health-chart-state health-chart-state--${mode}` });
  box.appendChild(el('span', { className: 'health-chart-state-text', text: message }));
  if (mode === 'error' && onRetry) {
    const retryBtn = el('button', {
      className: 'health-inline-btn',
      text: 'RETRY',
      attrs: { type: 'button' },
    });
    retryBtn.addEventListener('click', onRetry);
    box.appendChild(retryBtn);
  }
  container.appendChild(box);
}

function formatShortDate(isoDate: string): string {
  const parsed = new Date(`${isoDate}T00:00:00`);
  if (Number.isNaN(parsed.getTime())) return isoDate;
  return parsed.toLocaleDateString('en-US', { month: 'short', day: 'numeric' });
}

function getTrailingDateKeys(days: number, anchorDate?: string): string[] {
  const base = anchorDate ? new Date(`${anchorDate}T00:00:00`) : new Date();
  if (Number.isNaN(base.getTime())) {
    return [];
  }
  const result: string[] = [];
  for (let i = days - 1; i >= 0; i -= 1) {
    const d = new Date(base);
    d.setDate(d.getDate() - i);
    const yyyy = d.getFullYear();
    const mm = String(d.getMonth() + 1).padStart(2, '0');
    const dd = String(d.getDate()).padStart(2, '0');
    result.push(`${yyyy}-${mm}-${dd}`);
  }
  return result;
}

export function convertMetricValueForDisplay(
  metricType: string,
  value: number,
  canonicalUnit: string
): { value: number; unit: string } {
  const normType = metricType.toLowerCase();
  if (normType === 'weight' && canonicalUnit === 'kg' && state.health.weightUnit === 'lbs') {
    return { value: kgToLbs(value), unit: 'lbs' };
  }
  if (normType === 'distance' && canonicalUnit === 'km' && state.health.distanceUnit === 'mi') {
    return { value: kmToMiles(value), unit: 'mi' };
  }
  return { value, unit: canonicalUnit };
}

export function renderMetricTrendChart(
  container: HTMLElement,
  resource: ResourceState<MetricTrend>,
  onRetry: () => void
): void {
  const chartKey = 'dashboard-metric-trend';
  destroyChart(chartKey);

  if (resource.loading && !resource.data) {
    renderChartStatusBox(container, 'loading', 'Loading metric trend...');
    return;
  }
  if (resource.error && !resource.data) {
    renderChartStatusBox(container, 'error', resource.error, onRetry);
    return;
  }

  const trend = resource.data;
  if (!trend || trend.points.length === 0) {
    renderChartStatusBox(
      container,
      'no-data',
      `No ${state.health.metricTrendType.replace('_', ' ')} entries logged in the last ${state.health.metricTrendDays} days.`
    );
    return;
  }

  clearChildren(container);
  if (resource.error) {
    const errBar = el('div', { className: 'health-inline-error' });
    errBar.appendChild(el('span', { text: resource.error }));
    const retryBtn = el('button', {
      className: 'health-inline-btn',
      text: 'RETRY',
      attrs: { type: 'button' },
    });
    retryBtn.addEventListener('click', onRetry);
    errBar.appendChild(retryBtn);
    container.appendChild(errBar);
  }

  const convertedPoints = trend.points.map((pt) => {
    const conv = convertMetricValueForDisplay(trend.metric_type, pt.value, pt.unit);
    return { ...pt, value: conv.value, unit: conv.unit };
  });
  const displayUnit = convertedPoints[convertedPoints.length - 1]?.unit ?? '';
  const latest = convertedPoints[convertedPoints.length - 1];

  const wrap = el('div', { className: 'health-chart-canvas-wrap' });
  const canvas = el('canvas', {
    attrs: {
      role: 'img',
      'aria-label': `${trend.metric_type} trend over ${trend.days} days: ${convertedPoints.length} data points, latest ${latest.value} ${displayUnit} on ${latest.date}`,
    },
  });
  wrap.appendChild(canvas);
  container.appendChild(wrap);

  const chart = new Chart(canvas, {
    type: 'line',
    data: {
      labels: convertedPoints.map((p) => formatShortDate(p.date)),
      datasets: [
        {
          label: `${trend.metric_type.replace(/_/g, ' ')} (${displayUnit})`,
          data: convertedPoints.map((p) => p.value),
          borderColor: HUD_COLORS.accent,
          backgroundColor: 'rgba(181, 206, 204, 0.16)',
          pointBackgroundColor: HUD_COLORS.ice,
          pointBorderColor: HUD_COLORS.accent,
          pointRadius: 3.5,
          pointHoverRadius: 5,
          borderWidth: 2,
          tension: 0.28,
          fill: true,
        },
      ],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      plugins: {
        legend: { display: false },
        tooltip: {
          backgroundColor: '#171f22',
          borderColor: 'rgba(181, 206, 204, 0.3)',
          borderWidth: 1,
          titleColor: HUD_COLORS.ice,
          bodyColor: HUD_COLORS.slate,
          callbacks: {
            label: (ctx) => `${ctx.parsed.y} ${displayUnit}`,
          },
        },
      },
      scales: {
        x: {
          ticks: { color: HUD_COLORS.steel, maxTicksLimit: 7, font: { size: 10 } },
          grid: { color: HUD_COLORS.grid },
        },
        y: {
          ticks: { color: HUD_COLORS.steel, font: { size: 10 } },
          grid: { color: HUD_COLORS.grid },
        },
      },
    },
  });
  chartRegistry.set(chartKey, chart);
}

export function renderWeeklyBurnChart(
  container: HTMLElement,
  resource: ResourceState<WorkoutSummary>,
  anchorDate: string | undefined,
  onRetry: () => void
): void {
  const chartKey = 'dashboard-weekly-burn';
  destroyChart(chartKey);

  if (resource.loading && !resource.data) {
    renderChartStatusBox(container, 'loading', 'Loading weekly activity...');
    return;
  }
  if (resource.error && !resource.data) {
    renderChartStatusBox(container, 'error', resource.error, onRetry);
    return;
  }

  const summary = resource.data;
  if (!summary || summary.session_count === 0) {
    renderChartStatusBox(container, 'no-data', 'No workouts logged in the past 7 days.');
    return;
  }

  const byDate = new Map<string, WorkoutDailyBucket>();
  for (const item of summary.daily_breakdown) {
    byDate.set(item.date, item);
  }
  const dateKeys = getTrailingDateKeys(7, anchorDate);
  const labels = dateKeys.map(formatShortDate);
  const values = dateKeys.map((d) => byDate.get(d)?.calories_burned ?? 0);
  const totalBurn = values.reduce((acc, v) => acc + v, 0);

  if (totalBurn <= 0) {
    renderChartStatusBox(
      container,
      'no-data',
      `${summary.session_count} workout(s) logged, 0 kcal recorded (record weight in profile/metrics for calorie estimates).`
    );
    return;
  }

  clearChildren(container);
  if (resource.error) {
    const errBar = el('div', { className: 'health-inline-error' });
    errBar.appendChild(el('span', { text: resource.error }));
    const retryBtn = el('button', {
      className: 'health-inline-btn',
      text: 'RETRY',
      attrs: { type: 'button' },
    });
    retryBtn.addEventListener('click', onRetry);
    errBar.appendChild(retryBtn);
    container.appendChild(errBar);
  }

  const wrap = el('div', { className: 'health-chart-canvas-wrap' });
  const canvas = el('canvas', {
    attrs: {
      role: 'img',
      'aria-label': `Weekly calories burned across 7 days totaling ${totalBurn} kcal`,
    },
  });
  wrap.appendChild(canvas);
  container.appendChild(wrap);

  const chart = new Chart(canvas, {
    type: 'bar',
    data: {
      labels,
      datasets: [
        {
          label: 'Calories Burned (kcal)',
          data: values,
          backgroundColor: HUD_COLORS.bar,
          borderColor: HUD_COLORS.barBorder,
          borderWidth: 1,
          borderRadius: 4,
        },
      ],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      plugins: {
        legend: { display: false },
        tooltip: {
          backgroundColor: '#171f22',
          borderColor: 'rgba(181, 206, 204, 0.3)',
          borderWidth: 1,
          titleColor: HUD_COLORS.ice,
          bodyColor: HUD_COLORS.slate,
          callbacks: {
            label: (ctx) => `${ctx.parsed.y} kcal`,
          },
        },
      },
      scales: {
        x: {
          ticks: { color: HUD_COLORS.steel, font: { size: 10 } },
          grid: { display: false },
        },
        y: {
          beginAtZero: true,
          ticks: { color: HUD_COLORS.steel, font: { size: 10 } },
          grid: { color: HUD_COLORS.grid },
        },
      },
    },
  });
  chartRegistry.set(chartKey, chart);
}

export function renderMacroDoughnutChart(
  container: HTMLElement,
  totals: MacroTotals | null | undefined,
  loading: boolean,
  error: string | null,
  onRetry: () => void
): void {
  const chartKey = 'dashboard-macro-doughnut';
  destroyChart(chartKey);

  if (loading && !totals) {
    renderChartStatusBox(container, 'loading', 'Loading today’s macro balance...');
    return;
  }
  if (error && !totals) {
    renderChartStatusBox(container, 'error', error, onRetry);
    return;
  }

  const safeTotals: MacroTotals = totals ?? {
    calories: 0,
    protein_g: 0,
    carbs_g: 0,
    fat_g: 0,
    fiber_g: 0,
  };

  const proteinKcal = Math.max(0, safeTotals.protein_g) * 4;
  const carbsKcal = Math.max(0, safeTotals.carbs_g) * 4;
  const fatKcal = Math.max(0, safeTotals.fat_g) * 9;
  const totalMacroKcal = proteinKcal + carbsKcal + fatKcal;

  if (totalMacroKcal <= 0) {
    renderChartStatusBox(
      container,
      'no-data',
      'No macro calories logged today. Log a meal in Chat or Nutrition to view macro share.'
    );
    return;
  }

  const pPct = Math.round((proteinKcal / totalMacroKcal) * 100);
  const cPct = Math.round((carbsKcal / totalMacroKcal) * 100);
  const fPct = Math.max(0, 100 - pPct - cPct);

  clearChildren(container);
  const layout = el('div', { className: 'health-macro-doughnut-layout' });
  const wrap = el('div', { className: 'health-chart-canvas-wrap health-chart-canvas-wrap--doughnut' });
  const canvas = el('canvas', {
    attrs: {
      role: 'img',
      'aria-label': `Today's macro calorie share: Protein ${pPct}% (${safeTotals.protein_g}g), Carbs ${cPct}% (${safeTotals.carbs_g}g), Fat ${fPct}% (${safeTotals.fat_g}g). Fiber ${safeTotals.fiber_g}g.`,
    },
  });
  wrap.appendChild(canvas);

  const legend = el('div', { className: 'health-macro-legend' });
  const items = [
    {
      label: 'Protein',
      pct: pPct,
      grams: safeTotals.protein_g,
      kcal: Math.round(proteinKcal),
      cls: 'protein',
    },
    {
      label: 'Carbs',
      pct: cPct,
      grams: safeTotals.carbs_g,
      kcal: Math.round(carbsKcal),
      cls: 'carbs',
    },
    {
      label: 'Fat',
      pct: fPct,
      grams: safeTotals.fat_g,
      kcal: Math.round(fatKcal),
      cls: 'fat',
    },
  ];
  for (const item of items) {
    const row = el('div', { className: 'health-macro-legend-row' });
    row.append(
      el('span', { className: `health-macro-dot health-macro-dot--${item.cls}` }),
      el('span', { className: 'health-macro-legend-name', text: `${item.label} (${item.pct}%)` }),
      el('span', {
        className: 'health-macro-legend-val',
        text: `${item.grams}g · ${item.kcal} kcal`,
      })
    );
    legend.appendChild(row);
  }
  legend.appendChild(
    el('div', {
      className: 'health-macro-fiber-note',
      text: `Fiber (separate): ${safeTotals.fiber_g} g`,
    })
  );

  layout.append(wrap, legend);
  container.appendChild(layout);

  const chart = new Chart(canvas, {
    type: 'doughnut',
    data: {
      labels: [`Protein (${pPct}%)`, `Carbs (${cPct}%)`, `Fat (${fPct}%)`],
      datasets: [
        {
          data: [proteinKcal, carbsKcal, fatKcal],
          backgroundColor: [HUD_COLORS.protein, HUD_COLORS.carbs, HUD_COLORS.fat],
          borderColor: '#171f22',
          borderWidth: 2,
        },
      ],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      cutout: '64%',
      plugins: {
        legend: { display: false },
        tooltip: {
          backgroundColor: '#171f22',
          borderColor: 'rgba(181, 206, 204, 0.3)',
          borderWidth: 1,
          titleColor: HUD_COLORS.ice,
          bodyColor: HUD_COLORS.slate,
          callbacks: {
            label: (ctx) => `${ctx.label}: ${Math.round(Number(ctx.parsed))} kcal`,
          },
        },
      },
    },
  });
  chartRegistry.set(chartKey, chart);
}

const HEATMAP_LEVEL_COLORS: Record<0 | 1 | 2 | 3 | 4, { bg: string; border: string }> = {
  0: { bg: 'rgba(193, 209, 207, 0.12)', border: 'rgba(193, 209, 207, 0.24)' },
  1: { bg: 'rgba(137, 157, 139, 0.32)', border: 'rgba(137, 157, 139, 0.7)' },
  2: { bg: 'rgba(137, 157, 139, 0.55)', border: 'rgba(137, 157, 139, 0.9)' },
  3: { bg: 'rgba(181, 206, 204, 0.65)', border: '#b5cecc' },
  4: { bg: 'rgba(227, 238, 236, 0.85)', border: '#e3eeec' },
};

function getDurationIntensityLevel(minutes: number): 0 | 1 | 2 | 3 | 4 {
  if (minutes <= 0) return 0;
  if (minutes < 20) return 1;
  if (minutes < 45) return 2;
  if (minutes < 75) return 3;
  return 4;
}

export function renderWorkoutHeatmap(
  container: HTMLElement,
  summary: WorkoutSummary | null,
  days: number,
  anchorDate?: string,
  chartKey = 'workout-heatmap-duration'
): void {
  destroyChart(chartKey);
  clearChildren(container);

  const byDate = new Map<string, WorkoutDailyBucket>();
  for (const bucket of summary?.daily_breakdown ?? []) {
    byDate.set(bucket.date, bucket);
  }

  const dateKeys = getTrailingDateKeys(days, anchorDate);
  const readout = el('div', {
    className: 'health-heatmap-readout',
    text: 'Hover or focus a day cell to inspect duration and sessions.',
  });

  const grid = el('div', {
    className: `health-heatmap-grid${days <= 7 ? ' health-heatmap-grid--7d' : ''}`,
    attrs: { role: 'grid', 'aria-label': `Workout duration heatmap over ${days} days` },
  });

  const labels: string[] = [];
  const durations: number[] = [];
  const sessionCounts: number[] = [];
  const detailTexts: string[] = [];
  const barBgColors: string[] = [];
  const barBorderColors: string[] = [];

  for (const dateKey of dateKeys) {
    const bucket = byDate.get(dateKey);
    const minutes = bucket?.duration_minutes ?? 0;
    const sessions = bucket?.sessions ?? 0;
    const level = getDurationIntensityLevel(minutes);
    const shortDate = formatShortDate(dateKey);
    const detailText = `${shortDate} (${dateKey}): ${sessions} session${sessions === 1 ? '' : 's'}, ${minutes} min`;

    labels.push(shortDate);
    durations.push(minutes);
    sessionCounts.push(sessions);
    detailTexts.push(detailText);
    barBgColors.push(HEATMAP_LEVEL_COLORS[level].bg);
    barBorderColors.push(HEATMAP_LEVEL_COLORS[level].border);

    const cell = el('div', {
      className: `health-heatmap-cell level-${level}`,
      title: detailText,
      attrs: {
        role: 'gridcell',
        tabindex: '0',
        'aria-label': detailText,
      },
    });
    if (days <= 7) {
      cell.appendChild(
        el('span', {
          className: 'health-heatmap-cell-label',
          text: `${shortDate.split(' ')[0]} ${dateKey.slice(8)}`,
        })
      );
    }

    const updateReadout = (): void => {
      readout.textContent = detailText;
    };
    cell.addEventListener('mouseenter', updateReadout);
    cell.addEventListener('focus', updateReadout);
    grid.appendChild(cell);
  }

  const scaleLegend = el('div', { className: 'health-heatmap-legend' });
  scaleLegend.append(
    el('span', { text: '0m' }),
    el('span', { className: 'health-heatmap-swatch level-0' }),
    el('span', { className: 'health-heatmap-swatch level-1' }),
    el('span', { className: 'health-heatmap-swatch level-2' }),
    el('span', { className: 'health-heatmap-swatch level-3' }),
    el('span', { className: 'health-heatmap-swatch level-4' }),
    el('span', { text: '75m+' })
  );

  const footer = el('div', { className: 'health-heatmap-footer' });
  footer.append(readout, scaleLegend);

  const totalMinutes = durations.reduce((acc, v) => acc + v, 0);
  const chartWrap = el('div', { className: 'health-heatmap-chart-wrap' });
  const canvas = el('canvas', {
    attrs: {
      role: 'img',
      'aria-label': `Daily workout duration bar chart over ${days} days totaling ${totalMinutes} minutes`,
    },
  });
  chartWrap.appendChild(canvas);

  container.append(grid, footer, chartWrap);

  const chart = new Chart(canvas, {
    type: 'bar',
    data: {
      labels,
      datasets: [
        {
          label: 'Duration (min)',
          data: durations,
          backgroundColor: barBgColors,
          borderColor: barBorderColors,
          borderWidth: 1,
          borderRadius: 4,
          maxBarThickness: days <= 7 ? 28 : 12,
        },
      ],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      onHover: (_event, elements) => {
        if (elements.length > 0) {
          const idx = elements[0].index;
          if (detailTexts[idx]) {
            readout.textContent = detailTexts[idx];
          }
        }
      },
      plugins: {
        legend: { display: false },
        tooltip: {
          backgroundColor: '#171f22',
          borderColor: 'rgba(181, 206, 204, 0.3)',
          borderWidth: 1,
          titleColor: HUD_COLORS.ice,
          bodyColor: HUD_COLORS.slate,
          callbacks: {
            label: (ctx) => {
              const idx = ctx.dataIndex;
              const sessions = sessionCounts[idx] ?? 0;
              return `${ctx.parsed.y} min (${sessions} session${sessions === 1 ? '' : 's'})`;
            },
          },
        },
      },
      scales: {
        x: {
          ticks: {
            color: HUD_COLORS.steel,
            maxTicksLimit: days <= 7 ? 7 : 8,
            font: { size: 10 },
          },
          grid: { display: false },
        },
        y: {
          beginAtZero: true,
          suggestedMax: 30,
          ticks: {
            color: HUD_COLORS.steel,
            maxTicksLimit: 4,
            font: { size: 10 },
            callback: (val) => `${val}m`,
          },
          grid: { color: HUD_COLORS.grid },
        },
      },
    },
  });
  chartRegistry.set(chartKey, chart);
}
