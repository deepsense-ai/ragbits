import { usePetDefinition } from "../catalog";
import {
  useCallback,
  useLayoutEffect,
  useState,
  type CSSProperties,
  type ReactNode,
} from "react";
import { createPortal } from "react-dom";
import { Sprite } from "../Sprite";
import { HEART_FRAME, type PetFrame } from "../petSprites";

/** The rabbit itself, in one frame. */
export function Body({ frame }: { frame: PetFrame }) {
  const pet = usePetDefinition();
  return (
    <Sprite
      rows={pet.frames[frame]}
      className="ragbits-pet-scene-body"
      frame={frame}
    />
  );
}

export function Heart() {
  return <Sprite rows={HEART_FRAME} className="ragbits-pet-scene-heart" />;
}

/**
 * Bits flying out from one point: dust, dirt, sparks or confetti. Change `key` to throw a new
 * handful; each bit's direction comes from its index, so a burst looks the same every time.
 */
export function Burst({
  kind,
  count,
  spread = 40,
  rise = 30,
}: {
  kind: "dust" | "spark" | "confetti";
  count: number;
  spread?: number;
  rise?: number;
}) {
  return (
    <span className={`ragbits-pet-scene-burst is-${kind}`}>
      {Array.from({ length: count }, (_, index) => {
        const angle = ((index * 137.5) % 180) - 90;
        const reach = 0.45 + ((index * 7) % 10) / 18;
        return (
          <i
            key={index}
            style={
              {
                "--dx": `${Math.round(Math.sin((angle * Math.PI) / 180) * spread * reach)}px`,
                "--dy": `${-Math.round(rise * (0.4 + reach))}px`,
                "--spin": `${(index * 73) % 360}deg`,
                animationDelay: `${(index % 4) * 40}ms`,
              } as CSSProperties
            }
          />
        );
      })}
    </span>
  );
}

/** Renders into `host`, which stands as the positioning context while the rabbit is there. */
export function HostPortal({
  host,
  children,
}: {
  host: Element;
  children: ReactNode;
}) {
  useLayoutEffect(() => {
    host.classList.add("ragbits-pet-scene-host");
    const element = host instanceof HTMLElement ? host : null;
    const previous = element?.style.position ?? "";
    const position = element && getComputedStyle(element).position;
    const needsPosition = element && (!position || position === "static");
    if (needsPosition) element.style.position = "relative";
    return () => {
      host.classList.remove("ragbits-pet-scene-host");
      if (needsPosition) element.style.position = previous;
    };
  }, [host]);
  return createPortal(children, host);
}

/** Renders into the closest ancestor matching `selector`: the drawer or footer the rabbit stands in. */
export function ClosestHost({
  selector,
  children,
}: {
  selector: string;
  children: ReactNode;
}) {
  const [host, setHost] = useState<Element | null>(null);
  const anchor = useCallback(
    (node: HTMLSpanElement | null) =>
      setHost(node?.parentElement?.closest(selector) ?? null),
    [selector],
  );
  return (
    <>
      <span ref={anchor} hidden />
      {host && <HostPortal host={host}>{children}</HostPortal>}
    </>
  );
}
