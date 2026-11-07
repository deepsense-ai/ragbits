import "./style.css";
import { useCallback, useEffect, useState } from "react";
import { useChatSelector } from "@ragbits/agui-react";
import {
  ShellSurface,
  WorkspaceItem,
  WorkspacePortal,
  type ChatPlugin,
  type ChatPluginUiContext,
} from "@ragbits/chat";
import { Pet } from "./Pet";
import { PetHost } from "./moments/PetHost";
import { petStage } from "./moments/stage";
import { CollectionPanel } from "./CollectionPanel";
import { readCollection, type Collection } from "./api";

/** `features.pets.workspace_entry`: on unless the server says false (ADR 0248). */
export function workspaceEntry(featureConfig: unknown): boolean {
  return (featureConfig as { workspace_entry?: unknown } | null | undefined)?.workspace_entry !== false;
}

function PetsUi({ ctx, entry: given }: { ctx: ChatPluginUiContext; entry: boolean | undefined }) {
  // The host's own argument wins; otherwise the server's option decides.
  const entry = given ?? workspaceEntry(ctx.featureConfig);
  const [collection, setCollection] = useState<Collection | null>(null);
  const [open, setOpen] = useState(false);
  const [error, setError] = useState("");
  const [refresh, setRefresh] = useState(0);
  useEffect(() => {
    const reload = () => setRefresh((value) => value + 1);
    window.addEventListener("focus", reload);
    return () => window.removeEventListener("focus", reload);
  }, []);
  const phase = useChatSelector(ctx.store, (state) => state.phase);
  const request = useCallback(
    async (path: string, init?: RequestInit) => {
      const response = await fetch(`${ctx.apiUrl.replace(/\/$/, "")}${path}`, {
        ...init,
        credentials: "include",
        headers: { ...ctx.authHeaders, ...init?.headers },
      });
      if (response.status === 401) ctx.onAuthError();
      return response;
    },
    [ctx.apiUrl, ctx.authHeaders, ctx.onAuthError],
  );
  useEffect(() => {
    petStage.reset();
    setCollection(null);
    return () => petStage.reset();
  }, [request]);
  const full = ctx.variant === "full";
  useEffect(() => {
    // Nothing renders outside the full chat, so nothing is fetched there either.
    if (!full || phase !== "idle") return;
    let disposed = false;
    void readCollection(request)
      .then((value) => {
        if (!disposed) {
          setCollection(value);
          petStage.apply(value);
          setError("");
        }
      })
      .catch((cause) => {
        if (!disposed) setError(String(cause));
      });
    return () => {
      disposed = true;
    };
  }, [full, request, phase, open, refresh]);
  if (!full) return null;
  return (
    <>
      {entry && (
        <WorkspacePortal ctx={ctx}>
          <WorkspaceItem
            icon="sparkles"
            label="Pets"
            testId="pets-workspace-item"
            onPress={() => setOpen(true)}
          />
        </WorkspacePortal>
      )}
      {entry && (
      <ShellSurface
        shell={ctx.shell}
        kind="modal"
        id="pets.collection"
        open={open}
        onClose={() => setOpen(false)}
        title="Your pets"
        testId="pets-modal"
      >
        {collection ? (
          <CollectionPanel
            collection={collection}
            request={request}
            onSaved={setCollection}
          />
        ) : (
          <p role={error ? "alert" : "status"}>{error || "Loading pets…"}</p>
        )}
      </ShellSurface>
      )}
      {collection && (
        <>
          <Pet ctx={ctx} />
          <PetHost ctx={ctx} />
        </>
      )}
    </>
  );
}
/**
 * The pets plugin. `entry: false` leaves out the workspace's Pets entry and its dialog, for a host
 * that offers the collection in its own settings (with `PetPicker`); the pets still visit. Without
 * `entry` the server's `workspace_entry` option decides (`ragbits_pets.extension`, ADR 0248).
 */
export function petsPlugin({ entry }: { entry?: boolean } = {}): ChatPlugin {
  return { name: "pets", Ui: ({ ctx }) => <PetsUi ctx={ctx} entry={entry} /> };
}
export default petsPlugin();
export { PetPicker, unlockedCount } from "./PetPicker";
export { CollectionPanel } from "./CollectionPanel";
export { Pet } from "./Pet";
export { Sprite } from "./Sprite";
export * from "./petSprites";
export * from "./petSchedule";
export * from "./catalog";
export * from "./api";
export * from "./moments/stage";
export * from "./moments/moments";
export * from "./moments/surfaces";
export * from "./moments/mcp";
export * from "./TourPet";
export * from "./Preview";
