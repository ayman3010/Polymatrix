import { useState, useEffect } from "react";
import Navbar from "@/components/Navbar";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Alert, AlertDescription } from "@/components/ui/alert";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { Loader2, AlertCircle, CheckCircle2, ShieldAlert } from "lucide-react";
import LoginRequired from "@/components/LoginRequired";
import apiClient, { type StoredCredentials } from "@/lib/apiClient";
import { AUTH_CHANGED_EVENT } from "@/lib/authSession";

type Secret = "private_key" | "api_key" | "api_secret" | "api_passphrase";

const SECRETS: { field: Secret; label: string; empty: string }[] = [
  { field: "private_key", label: "Private key", empty: "Not stored" },
  { field: "api_key", label: "CLOB API key", empty: "Derived from the private key" },
  { field: "api_secret", label: "CLOB API secret", empty: "Derived from the private key" },
  { field: "api_passphrase", label: "CLOB API passphrase", empty: "Derived from the private key" },
];

const WALLET_TYPES: [string, string][] = [
  ["0", "0 · EOA"],
  ["1", "1 · Proxy"],
  ["2", "2 · Safe"],
  ["3", "3 · Deposit Wallet"],
];

const NO_SECRETS: Record<Secret, string> = { private_key: "", api_key: "", api_secret: "", api_passphrase: "" };

function stamp(iso?: string | null) {
  return iso ? `${iso.slice(0, 10)} ${iso.slice(11, 16)}` : "–";
}

export default function Settings() {
  const [isLoading, setIsLoading] = useState(false);
  const [isLoadingCredentials, setIsLoadingCredentials] = useState(true);
  const [isAuthenticated, setIsAuthenticated] = useState<boolean | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [success, setSuccess] = useState<string | null>(null);

  // Form state: a secret left empty keeps the stored value.
  const [secrets, setSecrets] = useState<Record<Secret, string>>(NO_SECRETS);
  const [funderAddress, setFunderAddress] = useState("");
  const [signatureType, setSignatureType] = useState("2");
  const [credentialsJson, setCredentialsJson] = useState("");
  const [inputMode, setInputMode] = useState<"manual" | "json">("manual");
  const [stored, setStored] = useState<StoredCredentials | null>(null);

  const loadStored = async () => {
    try {
      const data = await apiClient.getCredentials();
      setStored(data);
      if (data.stored) {
        setFunderAddress(data.funder_address ?? "");
        if (data.signature_type != null) setSignatureType(String(data.signature_type));
      }
    } catch {
      setStored(null);
    }
  };

  useEffect(() => {
    // Load again after a login to another account, so the form never shows the previous account.
    const readSession = () => {
      const token = localStorage.getItem("access_token");
      setIsAuthenticated(!!token);
      setStored(null);
      setFunderAddress("");
      setSecrets(NO_SECRETS);
      if (!token) return;
      setIsLoadingCredentials(true);
      // The stored fields; a secret value is never sent back.
      loadStored().finally(() => setIsLoadingCredentials(false));
    };
    readSession();
    window.addEventListener(AUTH_CHANGED_EVENT, readSession);
    return () => window.removeEventListener(AUTH_CHANGED_EVENT, readSession);
  }, []);

  const setSecret = (field: Secret, value: string) => setSecrets((s) => ({ ...s, [field]: value }));

  const parseJsonCredentials = () => {
    try {
      if (!credentialsJson.trim()) {
        setError("Please enter JSON credentials");
        return;
      }
      const parsed = JSON.parse(credentialsJson);
      setSecrets({
        private_key: parsed.private_key || "",
        api_key: parsed.api_key || "",
        api_secret: parsed.api_secret || "",
        api_passphrase: parsed.api_passphrase || "",
      });
      if (parsed.funder_address !== undefined) setFunderAddress(parsed.funder_address || "");
      if (parsed.signature_type !== undefined) setSignatureType(String(parsed.signature_type));
      setError(null);
      setSuccess("Credentials parsed. Review them and click Save.");
      setInputMode("manual");
    } catch (err: any) {
      setError(`Invalid JSON: ${err.message}`);
    }
  };

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setError(null);
    setSuccess(null);
    if (!stored?.stored && !secrets.private_key.trim()) {
      setError("Private key is required");
      return;
    }
    setIsLoading(true);
    try {
      // Only what changed is sent: a field that did not load is never cleared by mistake.
      const credentials: Record<string, string | number> = {};
      if (funderAddress.trim() !== (stored?.funder_address ?? "")) credentials.funder_address = funderAddress.trim();
      if (signatureType !== String(stored?.signature_type ?? "")) credentials.signature_type = parseInt(signatureType);
      for (const { field } of SECRETS) {
        if (secrets[field].trim()) credentials[field] = secrets[field].trim();
      }
      await apiClient.updateCredentials({ credentials });
      setSuccess("Credentials saved.");
      setSecrets(NO_SECRETS);
      setCredentialsJson("");
      await loadStored();
    } catch (err: any) {
      setError(err.message || "Failed to update credentials");
    } finally {
      setIsLoading(false);
    }
  };

  if (isAuthenticated === null) return null;
  if (!isAuthenticated) {
    return (
      <div className="min-h-screen bg-background text-foreground">
        <Navbar />
        <LoginRequired title="Log in to change trading settings" />
      </div>
    );
  }

  const disabled = isLoading || isLoadingCredentials;

  return (
    <div className="min-h-screen bg-background">
      <Navbar />
      <div className="max-w-4xl mx-auto px-3 pt-3 pb-4 sm:px-6 space-y-4 [&>h1:first-child+*]:!mt-0">
        <h1 className="sr-only">Trading Settings</h1>

        <Alert>
          <ShieldAlert className="h-4 w-4" />
          <AlertDescription>
            The private key controls the funds in your Polymarket wallet. Use a separate wallet that holds only the funds
            that your bots trade. Do not enter the key of your main wallet.
          </AlertDescription>
        </Alert>

        <Card>
          <CardHeader>
            <div className="flex items-center justify-between">
              <CardTitle>CLOB Credentials</CardTitle>
              <Button
                type="button"
                variant="outline"
                size="sm"
                onClick={() => setInputMode(inputMode === "manual" ? "json" : "manual")}
              >
                {inputMode === "manual" ? "Import from JSON" : "Manual Entry"}
              </Button>
            </div>
          </CardHeader>
          <CardContent>
            {error && (
              <Alert variant="destructive" className="mb-4">
                <AlertCircle className="h-4 w-4" />
                <AlertDescription>{error}</AlertDescription>
              </Alert>
            )}

            {success && (
              <Alert className="mb-4 border-green-500 bg-green-500/10">
                <CheckCircle2 className="h-4 w-4 text-green-500" />
                <AlertDescription className="text-green-500">{success}</AlertDescription>
              </Alert>
            )}

            <form onSubmit={handleSubmit} className="space-y-4">
              {inputMode === "json" ? (
                <div className="space-y-2">
                  <Label htmlFor="credentialsJson">Credentials JSON</Label>
                  <Textarea
                    id="credentialsJson"
                    placeholder='{"private_key": "0x...", "funder_address": "0x...", "signature_type": 3}'
                    value={credentialsJson}
                    onChange={(e) => setCredentialsJson(e.target.value)}
                    className="font-mono text-sm min-h-[120px]"
                    disabled={disabled}
                  />
                  <Button type="button" variant="outline" onClick={parseJsonCredentials} className="w-full" disabled={disabled}>
                    Parse and Fill Form
                  </Button>
                </div>
              ) : (
                <>
                  {SECRETS.map(({ field, label, empty }) => {
                    const isSet = stored?.[`${field}_set`];
                    return (
                      <div key={field} className="space-y-2">
                        <Label htmlFor={field}>{label}</Label>
                        <Input
                          id={field}
                          type="password"
                          autoComplete="off"
                          placeholder={isSet ? "Stored, encrypted · leave empty to keep" : empty}
                          value={secrets[field]}
                          onChange={(e) => setSecret(field, e.target.value)}
                          disabled={disabled}
                          className="font-mono"
                        />
                      </div>
                    );
                  })}

                  <div className="space-y-2">
                    <Label htmlFor="funderAddress">Wallet (funder) address</Label>
                    <Input
                      id="funderAddress"
                      type="text"
                      placeholder="0x..."
                      value={funderAddress}
                      onChange={(e) => setFunderAddress(e.target.value)}
                      disabled={disabled}
                      className="font-mono"
                    />
                  </div>

                  <div className="space-y-2">
                    <Label htmlFor="signatureType">Wallet type</Label>
                    <Select value={signatureType} onValueChange={setSignatureType} disabled={disabled}>
                      <SelectTrigger id="signatureType">
                        <SelectValue />
                      </SelectTrigger>
                      <SelectContent>
                        {WALLET_TYPES.map(([value, label]) => (
                          <SelectItem key={value} value={value}>{label}</SelectItem>
                        ))}
                      </SelectContent>
                    </Select>
                  </div>

                  {stored?.stored ? (
                    <div className="text-xs text-muted-foreground font-mono">
                      saved {stamp(stored.created_at)} · updated {stamp(stored.updated_at)}
                    </div>
                  ) : null}
                </>
              )}

              <div className="flex justify-end pt-2">
                <Button type="submit" disabled={disabled}>
                  {isLoading ? (
                    <>
                      <Loader2 className="mr-2 h-4 w-4 animate-spin" />
                      Saving...
                    </>
                  ) : (
                    "Save"
                  )}
                </Button>
              </div>
            </form>
          </CardContent>
        </Card>
      </div>
    </div>
  );
}
