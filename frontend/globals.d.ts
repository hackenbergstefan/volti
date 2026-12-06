/**
 * Ambient browser globals loaded outside TypeScript modules:
 * - OpenSheetMusicDisplay (served from /vendor/osmd.js)
 * - AudioWorkletGlobalScope APIs not included in TypeScript's default DOM lib
 */

declare global {
  interface OsmdGraphicMeasure {
    readonly MeasureNumber: number;
  }

  interface OsmdOptions {
    autoResize?: boolean;
    backend?: "svg" | "canvas";
    drawTitle?: boolean;
    disableCursor?: boolean;
    renderSingleHorizontalStaffline?: boolean;
  }

  interface OsmdInstance {
    Zoom: number;
    readonly GraphicSheet: {
      readonly MeasureList: ReadonlyArray<ReadonlyArray<OsmdGraphicMeasure | undefined> | undefined>;
    };
    load(content: Document | string): Promise<void>;
    render(): void;
  }

  const opensheetmusicdisplay: {
    OpenSheetMusicDisplay: new (container: HTMLElement, options?: OsmdOptions) => OsmdInstance;
  };

  interface AudioWorkletProcessorConstructor {
    new (options?: AudioWorkletNodeOptions): AudioWorkletProcessor;
  }

  class AudioWorkletProcessor {
    readonly port: MessagePort;
    constructor(options?: AudioWorkletNodeOptions);
    process(
      inputs: Float32Array[][],
      outputs: Float32Array[][],
      parameters: Record<string, Float32Array>,
    ): boolean;
  }

  function registerProcessor(
    name: string,
    processorCtor: AudioWorkletProcessorConstructor,
  ): void;
}

export {};
