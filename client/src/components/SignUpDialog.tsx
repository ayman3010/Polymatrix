import { useRef, useState } from "react";
import { Link } from "wouter";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Button } from "@/components/ui/button";
import { ChevronLeft } from "lucide-react";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import apiClient from "@/lib/apiClient";
import { saveSession } from "@/lib/authSession";
import { Loader2, AlertCircle } from "lucide-react";
import { Alert, AlertDescription } from "@/components/ui/alert";

interface SignUpDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onSuccess?: (data: { access_token: string; refresh_token: string; user: any }) => void;
  onLogIn?: () => void;
}

declare global {
  interface Window {
    ethereum?: {
      isMetaMask?: boolean;
      request: (args: { method: string; params?: any[] }) => Promise<any>;
      selectedAddress?: string;
    };
  }
}

function validEmail(value: string) {
  return /^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(value);
}

export default function SignUpDialog({ open, onOpenChange, onSuccess, onLogIn }: SignUpDialogProps) {
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [walletAddress, setWalletAddress] = useState("");
  const [username, setUsername] = useState("");
  const [isLoading, setIsLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const submitting = useRef(false);

  const connectWallet = async () => {
    if (!window.ethereum) {
      setError("No browser wallet was found. Paste the address that starts with 0x.");
      return;
    }

    try {
      const accounts = await window.ethereum.request({
        method: "eth_requestAccounts",
      });

      if (accounts && accounts.length > 0) {
        setWalletAddress(accounts[0]);
        setError(null);
      }
    } catch (err: any) {
      setError(err.message || "Could not connect the browser wallet");
    }
  };

  const handleSignUp = async () => {
    if (submitting.current) return;
    submitting.current = true;
    setError(null);
    setIsLoading(true);

    try {
      if (!email) {
        setError("Email is required");
        setIsLoading(false);
        return;
      }
      if (!validEmail(email.trim())) {
        setError("Enter a valid email address");
        setIsLoading(false);
        return;
      }
      if (!password) {
        setError("Password is required");
        setIsLoading(false);
        return;
      }
      if (!walletAddress) {
        setError("A wallet address is required. Paste the address that starts with 0x.");
        setIsLoading(false);
        return;
      }
      if (!/^0x[a-fA-F0-9]{40}$/.test(walletAddress.trim())) {
        setError("The wallet address should start with 0x and be 42 characters.");
        setIsLoading(false);
        return;
      }

      const result = await apiClient.register({
        email: email.trim(),
        password: password,
        wallet_address: walletAddress.trim(),
        username: username || undefined,
      });

      saveSession(result);
      onSuccess?.(result);
      onOpenChange(false);
      setEmail("");
      setPassword("");
      setWalletAddress("");
      setUsername("");
    } catch (err: any) {
      setError(err.message || "Registration failed");
    } finally {
      submitting.current = false;
      setIsLoading(false);
    }
  };

  const handleClose = () => {
    if (!isLoading) {
      onOpenChange(false);
      setError(null);
    }
  };

  return (
    <Dialog open={open} onOpenChange={handleClose}>
      <DialogContent className="sm:max-w-[520px] sm:max-h-[90vh] sm:overflow-hidden sm:flex sm:flex-col phone-sheet">
        <DialogHeader className="max-sm:text-left shrink-0">
          <button
            type="button"
            onClick={handleClose}
            aria-label="Back"
            className="sm:hidden -ml-2 mb-2 h-9 w-9 flex items-center justify-center text-foreground"
          >
            <ChevronLeft className="h-6 w-6" />
          </button>
          <DialogTitle className="max-sm:text-[28px] max-sm:font-bold pr-8">Sign up</DialogTitle>
          <DialogDescription>
            Create a free account for bots and saved orders. You can look up traders and markets without an account. Sign up does not ask for a private key.
          </DialogDescription>
        </DialogHeader>

        {error && (
          <Alert variant="destructive" className="shrink-0">
            <AlertCircle className="h-4 w-4" />
            <AlertDescription>{error}</AlertDescription>
          </Alert>
        )}

        <div className="space-y-4 py-2 sm:min-h-0 sm:flex-1 sm:overflow-y-auto">
          <div className="space-y-2">
            <Label htmlFor="signup-email">Email</Label>
            <Input
              id="signup-email"
              type="email"
              placeholder="you@email.com"
              value={email}
              onChange={(e) => setEmail(e.target.value)}
              required
              autoComplete="email"
            />
          </div>

          <div className="space-y-2">
            <Label htmlFor="signup-password">Password</Label>
            <Input
              id="signup-password"
              type="password"
              placeholder="Password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              required
              autoComplete="new-password"
            />
          </div>

          <div className="space-y-2">
            <Label htmlFor="signup-username">Name (optional)</Label>
            <Input
              id="signup-username"
              type="text"
              placeholder="Your name"
              value={username}
              onChange={(e) => setUsername(e.target.value)}
            />
          </div>

          <div className="space-y-2">
            <Label htmlFor="signup-wallet">Wallet address</Label>
            <div className="flex gap-2">
              <Input
                id="signup-wallet"
                type="text"
                placeholder="Starts with 0x"
                value={walletAddress}
                onChange={(e) => setWalletAddress(e.target.value)}
                disabled={isLoading}
              />
              <Button
                type="button"
                variant="outline"
                onClick={connectWallet}
                disabled={isLoading}
              >
                Use browser wallet
              </Button>
            </div>
          </div>

          <p className="text-xs text-muted-foreground leading-relaxed">
            A trading key is added later in Settings, and only if a bot will trade. Read the{" "}
            <Link href="/pricing" className="underline" onClick={handleClose}>Pricing</Link>,{" "}
            <Link href="/terms" className="underline" onClick={handleClose}>Terms</Link>, and{" "}
            <Link href="/privacy" className="underline" onClick={handleClose}>Privacy</Link> pages first.
          </p>
        </div>

        <DialogFooter className="shrink-0 max-sm:mt-auto max-sm:flex-col-reverse max-sm:gap-2 max-sm:[&>button]:h-12 max-sm:[&>button]:w-full max-sm:[&>button]:rounded-full max-sm:[&>button]:text-[17px]">
          <Button type="button" variant="outline" onClick={handleClose} disabled={isLoading}>
            Cancel
          </Button>
          {onLogIn && (
            <Button type="button" variant="outline" onClick={onLogIn} disabled={isLoading}>
              Log in
            </Button>
          )}
          <Button type="button" onClick={handleSignUp} disabled={isLoading}>
            {isLoading ? (
              <>
                <Loader2 className="mr-2 h-4 w-4 animate-spin" />
                Creating account...
              </>
            ) : (
              "Create account"
            )}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
