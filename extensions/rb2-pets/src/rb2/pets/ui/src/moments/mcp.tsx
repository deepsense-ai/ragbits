import { useEffect, useRef, useState, type ReactNode } from "react";
import { CarMoment } from "./moments";
import { ClosestHost } from "./scene";
import { petStage } from "./stage";

/**
 * Connect via MCP: `drive(client)` sends the car along the drawer floor, once per assistant while
 * the page is open. The app cannot tell when an assistant actually connects, so the setup step
 * the user just took (copying the command, opening the add link) stands for it.
 */
export function useMcpPet(isOpen: boolean): {
  drive: (client: string) => void;
  rabbit: ReactNode;
} {
  const driven = useRef(new Set<string>());
  const [driving, setDriving] = useState(false);
  // Closing the drawer mid-drive ends the drive: the stage is free for the next moment.
  useEffect(() => {
    if (isOpen || !driving) return;
    petStage.release("drive");
    setDriving(false);
  }, [isOpen, driving]);
  const drive = (client: string) => {
    if (driven.current.has(client) || !petStage.claim("drive")) return;
    driven.current.add(client);
    setDriving(true);
  };
  const rabbit = driving && (
    <ClosestHost selector="[role=dialog]">
      <CarMoment
        onDone={() => {
          petStage.release("drive");
          setDriving(false);
        }}
      />
    </ClosestHost>
  );
  return { drive, rabbit };
}
