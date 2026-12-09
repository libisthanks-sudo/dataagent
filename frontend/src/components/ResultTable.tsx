import { formatNumber, formatPercent } from "../utils";

type CellValue = unknown;

interface ResultTableProps {
  columns: string[];
  rows: CellValue[][] | Array<Record<string, CellValue>>;
  truncated?: boolean;
  totalRows?: number;
}

function isPercentColumn(column: string): boolean {
  return (
    column.includes("占比") ||
    column.includes("比例") ||
    column.includes("率") ||
    column.toLowerCase().includes("rate") ||
    column.toLowerCase().includes("contrib")
  );
}

function formatCell(column: string, value: CellValue): string {
  if (value === null || value === undefined || value === "") {
    return "—";
  }
  if (typeof value === "boolean") {
    return value ? "是" : "否";
  }
  if (typeof value === "number") {
    if (isPercentColumn(column) && Math.abs(value) <= 1.000001) {
      return formatPercent(value, 1);
    }
    return formatNumber(value, 2);
  }
  return String(value);
}

export function ResultTable({ columns, rows, truncated, totalRows }: ResultTableProps) {
  if (!columns.length || !rows.length) {
    return null;
  }
  const matrix = rows.map((row) =>
    Array.isArray(row) ? row : columns.map((column) => (row as Record<string, CellValue>)[column]),
  );
  return (
    <div className="result-table-wrap">
      <div className="table-scroll">
        <table className="result-table">
          <thead>
            <tr>
              {columns.map((column) => (
                <th key={column}>{column}</th>
              ))}
            </tr>
          </thead>
          <tbody>
            {matrix.map((row, rowIndex) => (
              <tr key={rowIndex}>
                {columns.map((column, columnIndex) => (
                  <td key={column} title={String(row[columnIndex] ?? "")}>
                    {formatCell(column, row[columnIndex])}
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {truncated ? (
        <p className="result-truncated">
          结果已截断{typeof totalRows === "number" ? `（共 ${totalRows} 行）` : ""}，仅展示前{" "}
          {matrix.length} 行。
        </p>
      ) : null}
    </div>
  );
}
