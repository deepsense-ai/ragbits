import { framePixels, type PetFrame } from "./petSprites";
const PIXEL = 4;
/** One pixel-art frame of the rabbit (or its heart), drawn at the pet's pixel size. */
export function Sprite({
  rows,
  className,
  frame,
}: {
  rows: readonly string[];
  className: string;
  frame?: PetFrame;
}) {
  const width = rows[0].length;
  const height = rows.length;
  return (
    <svg
      className={className}
      data-frame={frame}
      viewBox={`0 0 ${width} ${height}`}
      width={width * PIXEL}
      height={height * PIXEL}
      shapeRendering="crispEdges"
      aria-hidden="true"
      focusable="false"
    >
      {framePixels(rows).map(([x, y, fill]) => (
        <rect
          key={`${x}-${y}`}
          x={x}
          y={y}
          width={1}
          height={1}
          style={{ fill }}
        />
      ))}
    </svg>
  );
}
