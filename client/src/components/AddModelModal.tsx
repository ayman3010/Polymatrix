import { useState, useRef } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogDescription,
} from "@/components/ui/dialog";
import { useToast } from "@/hooks/use-toast";
import { Upload, FileCheck, AlertCircle, Loader2, X, CheckCircle2, ShieldAlert, ShieldCheck } from "lucide-react";

const FEATURE_FIELDS = [
  "coin",
  "5m_timestamp",
  "strike_price",
  "previous_strike_price",
  "last_5min_vol",
  "last_1min_vol",
  "last_30s_vol",
  "last_150s_vol",
  "last_5min_return",
  "last_1min_return",
  "last_30s_return",
  "last_150s_return",
  "prev_5min_max_price",
  "prev_5min_min_price",
  "prev_5min_max_return",
  "prev_5min_min_return",
] as const;

type ValidationState = "idle" | "validating" | "passed" | "failed";

interface AccuracyDatasetResult {
  name: string;
  coin: string;
  rows_evaluated: number;
}

interface AccuracyTestResult {
  ran: boolean;
  accuracy: number | null;
  dataset: AccuracyDatasetResult | null;
}

interface ValidationResult {
  valid: boolean;
  feature_columns: string[];
  invalid_columns: string[];
  accuracy_test?: AccuracyTestResult;
}

interface AddModelModalProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
}

export function AddModelModal({ open, onOpenChange }: AddModelModalProps) {
  const [title, setTitle] = useState("");
  const [description, setDescription] = useState("");
  const [selectedFile, setSelectedFile] = useState<File | null>(null);
  const [dragOver, setDragOver] = useState(false);
  const [isUploading, setIsUploading] = useState(false);
  const [fileError, setFileError] = useState<string | null>(null);
  const [validationState, setValidationState] = useState<ValidationState>("idle");
  const [validationResult, setValidationResult] = useState<ValidationResult | null>(null);

  const fileInputRef = useRef<HTMLInputElement>(null);
  const { toast } = useToast();
  const queryClient = useQueryClient();

  function formatPercent(value: number | null | undefined): string {
    if (value == null) {
      return "N/A";
    }
    return `${(value * 100).toFixed(2)}%`;
  }

  function resetForm() {
    setTitle("");
    setDescription("");
    setSelectedFile(null);
    setFileError(null);
    setIsUploading(false);
    setValidationState("idle");
    setValidationResult(null);
    if (fileInputRef.current) {
      fileInputRef.current.value = "";
    }
  }

  function handleOpenChange(val: boolean) {
    if (!val) {
      resetForm();
    }
    onOpenChange(val);
  }

  function validateFile(file: File): string | null {
    if (!file.name.endsWith(".joblib")) {
      return "File must be a .joblib file";
    }
    const namePart = file.name.slice(0, -".joblib".length);
    if (!namePart) {
      return "File name is invalid";
    }
    return null;
  }

  function handleFileSelect(file: File) {
    const error = validateFile(file);
    setFileError(error);
    setValidationState("idle");
    setValidationResult(null);
    if (!error) {
      setSelectedFile(file);
    } else {
      setSelectedFile(null);
      if (fileInputRef.current) {
        fileInputRef.current.value = "";
      }
    }
  }

  function handleFileInputChange(e: React.ChangeEvent<HTMLInputElement>) {
    const file = e.target.files?.[0];
    if (file) handleFileSelect(file);
  }

  function handleDragOver(e: React.DragEvent) {
    e.preventDefault();
    setDragOver(true);
  }

  function handleDragLeave() {
    setDragOver(false);
  }

  function handleDrop(e: React.DragEvent) {
    e.preventDefault();
    setDragOver(false);
    const file = e.dataTransfer.files?.[0];
    if (file) handleFileSelect(file);
  }

  function handleRemoveFile() {
    setSelectedFile(null);
    setFileError(null);
    setValidationState("idle");
    setValidationResult(null);
    if (fileInputRef.current) {
      fileInputRef.current.value = "";
    }
  }

  async function handleValidate() {
    if (!selectedFile) return;

    setValidationState("validating");
    setValidationResult(null);

    try {
      const formData = new FormData();
      formData.append("file", selectedFile);

      const token = localStorage.getItem("access_token");
      const res = await fetch("/api/strategies/validate-model", {
        method: "POST",
        body: formData,
        headers: token ? { Authorization: `Bearer ${token}` } : {},
      });

      const body = await res.json().catch(() => ({}));

      if (!res.ok) {
        const message = body?.error || `Validation failed (${res.status})`;
        throw new Error(message);
      }

      const result: ValidationResult = body;
      setValidationResult(result);
      setValidationState(result.valid ? "passed" : "failed");
    } catch (err: unknown) {
      const message = err instanceof Error ? err.message : "Validation request failed";
      setValidationState("failed");
      setValidationResult({ valid: false, feature_columns: [], invalid_columns: [] });
      toast({ title: "Validation error", description: message, variant: "destructive" });
    }
  }

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault();

    if (!selectedFile) {
      setFileError("Please select a .joblib model file");
      return;
    }
    if (!title.trim()) {
      toast({ title: "Title is required", variant: "destructive" });
      return;
    }
    if (!description.trim()) {
      toast({ title: "Description is required", variant: "destructive" });
      return;
    }

    setIsUploading(true);

    try {
      const formData = new FormData();
      formData.append("file", selectedFile);
      formData.append("title", title.trim());
      formData.append("description", description.trim());

      const token = localStorage.getItem("access_token");
      const res = await fetch("/api/strategies/upload-model", {
        method: "POST",
        body: formData,
        headers: token ? { Authorization: `Bearer ${token}` } : {},
      });

      if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        const message = body?.error || `Upload failed (${res.status})`;
        throw new Error(message);
      }

      await queryClient.invalidateQueries({ queryKey: ["strategies"] });

      toast({
        title: "Model uploaded",
        description: `Strategy "${title.trim()}" has been registered successfully.`,
      });

      handleOpenChange(false);
    } catch (err: unknown) {
      const message = err instanceof Error ? err.message : "Failed to upload model";
      toast({ title: "Upload failed", description: message, variant: "destructive" });
    } finally {
      setIsUploading(false);
    }
  }

  const strategyName = selectedFile
    ? selectedFile.name.slice(0, -".joblib".length)
    : null;

  const isSubmitDisabled =
    isUploading ||
    !selectedFile ||
    !title.trim() ||
    !description.trim() ||
    validationState !== "passed";

  return (
    <Dialog open={open} onOpenChange={handleOpenChange}>
      <DialogContent className="sm:max-w-lg">
        <DialogHeader>
          <DialogTitle data-testid="text-add-model-title">Add Model</DialogTitle>
          <DialogDescription className="sr-only">
            Validate a trained .joblib model bundle first. The file is only saved when you click Upload Model.
          </DialogDescription>
        </DialogHeader>

        <form onSubmit={handleSubmit} className="space-y-5 mt-2">
          <div className="space-y-1.5">
            <Label htmlFor="model-title">Title</Label>
            <Input
              id="model-title"
              data-testid="input-model-title"
              placeholder="e.g. BTC 5m Gradient Boosting"
              value={title}
              onChange={(e) => setTitle(e.target.value)}
              disabled={isUploading}
            />
          </div>

          <div className="space-y-1.5">
            <Label htmlFor="model-description">Description</Label>
            <Textarea
              id="model-description"
              data-testid="input-model-description"
              placeholder="Describe what this model does, the coin it targets, and the timeframe…"
              value={description}
              onChange={(e) => setDescription(e.target.value)}
              disabled={isUploading}
              className="resize-none"
              rows={3}
            />
          </div>

          <div className="space-y-1.5">
            <Label>Model File</Label>
            {selectedFile ? (
              <div
                className="flex items-center gap-3 rounded-md border p-3 bg-muted/40"
                data-testid="container-selected-file"
              >
                <FileCheck className="w-5 h-5 text-green-600 shrink-0" />
                <div className="flex-1 min-w-0">
                  <p className="text-sm font-medium truncate" data-testid="text-file-name">
                    {selectedFile.name}
                  </p>
                  {strategyName && (
                    <p className="text-xs text-muted-foreground">
                      Strategy name: <span className="font-mono">{strategyName}</span>
                    </p>
                  )}
                </div>
                <Button
                  type="button"
                  size="icon"
                  variant="ghost"
                  onClick={handleRemoveFile}
                  disabled={isUploading || validationState === "validating"}
                  data-testid="button-remove-file"
                >
                  <X className="w-4 h-4" />
                </Button>
              </div>
            ) : (
              <div
                role="button"
                tabIndex={0}
                data-testid="dropzone-model-file"
                onClick={() => fileInputRef.current?.click()}
                onKeyDown={(e) => e.key === "Enter" && fileInputRef.current?.click()}
                onDragOver={handleDragOver}
                onDragLeave={handleDragLeave}
                onDrop={handleDrop}
                className={[
                  "flex flex-col items-center justify-center gap-2 rounded-md border-2 border-dashed cursor-pointer py-8 px-4 transition-colors",
                  dragOver
                    ? "border-primary bg-primary/5"
                    : "border-border hover-elevate",
                  isUploading ? "pointer-events-none opacity-50" : "",
                ].join(" ")}
              >
                <Upload className="w-7 h-7 text-muted-foreground" />
                <p className="text-sm text-muted-foreground text-center">
                  Drag and drop your <span className="font-mono font-semibold">.joblib</span> file here,
                  or <span className="underline">click to browse</span>
                </p>
              </div>
            )}

            <input
              ref={fileInputRef}
              type="file"
              accept=".joblib"
              className="hidden"
              onChange={handleFileInputChange}
              data-testid="input-file-hidden"
            />

            {fileError && (
              <div className="flex items-center gap-1.5 text-destructive text-sm" data-testid="text-file-error">
                <AlertCircle className="w-4 h-4 shrink-0" />
                {fileError}
              </div>
            )}

            {selectedFile && validationState === "idle" && (
              <div className="space-y-2">
                <Button
                  type="button"
                  variant="outline"
                  onClick={handleValidate}
                  disabled={isUploading}
                  data-testid="button-validate-model"
                  className="w-full"
                >
                  <ShieldCheck className="w-4 h-4" />
                  Validate Model
                </Button>
              </div>
            )}

            {validationState === "validating" && (
              <div
                className="flex items-center gap-2 text-sm text-muted-foreground"
                data-testid="status-validating"
              >
                <Loader2 className="w-4 h-4 animate-spin shrink-0" />
                Validating model and running accuracy test…
              </div>
            )}

            {validationState === "passed" && validationResult && (
              <div
                className="rounded-md border border-green-200 bg-green-50 dark:border-green-800 dark:bg-green-950/30 p-3 space-y-3"
                data-testid="banner-validation-passed"
              >
                <div className="flex items-center gap-2 text-green-700 dark:text-green-400 text-sm font-medium">
                  <CheckCircle2 className="w-4 h-4 shrink-0" />
                  Validation passed — all feature columns are recognized
                </div>
                {validationResult.accuracy_test?.ran && (
                  <div className="rounded border border-green-200/70 bg-white/70 p-2 dark:border-green-800/70 dark:bg-green-950/20">
                    <p className="text-[11px] uppercase tracking-wide text-muted-foreground">
                      Accuracy
                    </p>
                    <p className="text-sm font-semibold" data-testid="text-model-accuracy">
                      {formatPercent(validationResult.accuracy_test.accuracy)}
                    </p>
                  </div>
                )}
                {validationResult.accuracy_test?.dataset ? (
                  <div className="space-y-1">
                    <p className="text-xs text-muted-foreground font-medium">Validated dataset:</p>
                    <div
                      className="rounded border border-green-200/70 bg-white/70 px-2 py-1.5 text-xs dark:border-green-800/70 dark:bg-green-950/20"
                      data-testid="validation-dataset"
                    >
                      <p className="font-mono truncate">{validationResult.accuracy_test.dataset.name}</p>
                      <p className="text-muted-foreground">
                        {validationResult.accuracy_test.dataset.coin} • {validationResult.accuracy_test.dataset.rows_evaluated} rows
                      </p>
                    </div>
                  </div>
                ) : null}
                <div className="flex flex-wrap gap-1" data-testid="list-valid-columns">
                  {validationResult.feature_columns.map((col) => (
                    <span
                      key={col}
                      className="font-mono text-xs px-1.5 py-0.5 rounded bg-green-100 dark:bg-green-900/40 text-green-800 dark:text-green-300"
                      data-testid={`tag-valid-col-${col}`}
                    >
                      {col}
                    </span>
                  ))}
                </div>
              </div>
            )}

            {validationState === "failed" && validationResult && (
              <div
                className="rounded-md border border-destructive/30 bg-destructive/5 p-3 space-y-2"
                data-testid="banner-validation-failed"
              >
                <div className="flex items-center gap-2 text-destructive text-sm font-medium">
                  <ShieldAlert className="w-4 h-4 shrink-0" />
                  Validation failed — unrecognized feature columns detected
                </div>
                {validationResult.invalid_columns.length > 0 && (
                  <div className="space-y-1">
                    <p className="text-xs text-muted-foreground font-medium">Unrecognized columns:</p>
                    <div className="flex flex-wrap gap-1" data-testid="list-invalid-columns">
                      {validationResult.invalid_columns.map((col) => (
                        <span
                          key={col}
                          className="font-mono text-xs px-1.5 py-0.5 rounded bg-destructive/10 text-destructive"
                          data-testid={`tag-invalid-col-${col}`}
                        >
                          {col}
                        </span>
                      ))}
                    </div>
                  </div>
                )}
                <div className="space-y-1">
                  <p className="text-xs text-muted-foreground font-medium">Allowed feature columns:</p>
                  <div className="flex flex-wrap gap-1" data-testid="list-allowed-columns">
                    {FEATURE_FIELDS.map((col) => (
                      <span
                        key={col}
                        className="font-mono text-xs px-1.5 py-0.5 rounded bg-muted text-muted-foreground"
                        data-testid={`tag-allowed-col-${col}`}
                      >
                        {col}
                      </span>
                    ))}
                  </div>
                </div>
                <Button
                  type="button"
                  variant="outline"
                  onClick={handleValidate}
                  disabled={isUploading}
                  data-testid="button-retry-validate"
                  className="w-full mt-1"
                >
                  <ShieldCheck className="w-4 h-4" />
                  Retry Validation
                </Button>
              </div>
            )}
          </div>

          <div className="flex justify-end gap-2 pt-1">
            <Button
              type="button"
              variant="outline"
              onClick={() => handleOpenChange(false)}
              disabled={isUploading}
              data-testid="button-cancel-add-model"
            >
              Cancel
            </Button>
            <Button
              type="submit"
              disabled={isSubmitDisabled}
              data-testid="button-submit-add-model"
            >
              {isUploading ? (
                <>
                  <Loader2 className="w-4 h-4 animate-spin" />
                  Uploading…
                </>
              ) : (
                <>
                  <Upload className="w-4 h-4" />
                  Upload Model
                </>
              )}
            </Button>
          </div>
        </form>
      </DialogContent>
    </Dialog>
  );
}
