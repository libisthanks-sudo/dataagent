import { BarChart, LineChart } from "echarts/charts";
import {
  GridComponent,
  LegendComponent,
  TitleComponent,
  TooltipComponent,
} from "echarts/components";
import * as echarts from "echarts/core";
import { CanvasRenderer } from "echarts/renderers";
import { useEffect, useRef } from "react";

import type { ChartSpec } from "../types";

echarts.use([
  BarChart,
  LineChart,
  GridComponent,
  LegendComponent,
  TitleComponent,
  TooltipComponent,
  CanvasRenderer,
]);

interface ChartViewProps {
  chart: ChartSpec;
}

export function ChartView({ chart }: ChartViewProps) {
  const containerRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    const container = containerRef.current;
    if (!container) {
      return;
    }
    const instance = echarts.init(container, undefined, { renderer: "canvas" });
    instance.setOption(chart.option as echarts.EChartsCoreOption, true);

    const observer = new ResizeObserver(() => instance.resize());
    observer.observe(container);
    return () => {
      observer.disconnect();
      instance.dispose();
    };
  }, [chart]);

  return <div className="chart-canvas" ref={containerRef} role="img" aria-label="分析结果图表" />;
}
