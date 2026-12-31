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

interface SignInDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onSuccess?: (data: { access_token: string; refresh_token: string; user: any }) => void;
  onSignUp?: () => void;
}


export default function SignInDialog({ open, onOpenChange, onSuccess, onSignUp }: SignInDialogProps) {
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [isLoading, setIsLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const submitting = useRef(false);

  const handleSignIn = async () => {
    if (submitting.current) return;
    submitting.current = true;
    setError(null);
    setIsLoading(true);

    try {
      if (!email || !password) {
        setError("Please enter both email and password");
        setIsLoading(false);
        return;
      }

      // Login with email and password
      const result = await apiClient.login({
        email: email,
        password: password,
      });

      // Store the new tokens and drop the data cached for the previous account.
      saveSession(result);

      onSuccess?.(result);
      onOpenChange(false);
      
      // Reset form
      setEmail("");
      setPassword("");
    } catch (err: any) {
      setError(err.message || "Login failed. Please check your email and password.");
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
      <DialogContent className="sm:max-w-[500px] phone-sheet">
        <DialogHeader className="max-sm:text-left">
          {/* Phones: a back arrow closes the full-screen sheet. */}
          <button
            type="button"
            onClick={handleClose}
            aria-label="Back"
            className="sm:hidden -ml-2 mb-2 h-9 w-9 flex items-center justify-center text-foreground"
          >
            <ChevronLeft className="h-6 w-6" />
          </button>
          <DialogTitle className="max-sm:text-[28px] max-sm:font-bold"><span className="max-sm:hidden">Sign In</span><span className="sm:hidden">Log in</span></DialogTitle>
          <DialogDescription>
            Enter your email and password to log in. Read{" "}
            <Link href="/pricing" className="underline" onClick={handleClose}>Pricing</Link>,{" "}
            <Link href="/terms" className="underline" onClick={handleClose}>Terms</Link>, and{" "}
            <Link href="/privacy" className="underline" onClick={handleClose}>Privacy</Link> first.
          </DialogDescription>
        </DialogHeader>

        {error && (
          <Alert variant="destructive">
            <AlertCircle className="h-4 w-4" />
            <AlertDescription>{error}</AlertDescription>
          </Alert>
        )}

        <div className="space-y-4 py-4">
          <div className="space-y-2">
            <Label htmlFor="email">Email</Label>
            <Input
              id="email"
              type="email"
              placeholder="your@email.com"
              value={email}
              onChange={(e) => setEmail(e.target.value)}
              disabled={isLoading}
              autoComplete="email"
            />
          </div>

          <div className="space-y-2">
            <Label htmlFor="password">Password</Label>
            <Input
              id="password"
              type="password"
              placeholder="••••••••"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              disabled={isLoading}
              autoComplete="current-password"
            />
          </div>
        </div>

        <DialogFooter className="max-sm:mt-auto max-sm:flex-col-reverse max-sm:gap-2 max-sm:[&>button]:h-12 max-sm:[&>button]:w-full max-sm:[&>button]:rounded-full max-sm:[&>button]:text-[17px]">
          <Button
            type="button"
            variant="outline"
            onClick={handleClose}
            disabled={isLoading}
            className="max-sm:hidden"
          >
            Cancel
          </Button>
          {onSignUp && (
            <Button type="button" variant="outline" onClick={onSignUp} disabled={isLoading}>
              Sign up
            </Button>
          )}
          <Button
            type="button"
            onClick={handleSignIn}
            disabled={isLoading || !email || !password}
          >
            {isLoading ? (
              <>
                <Loader2 className="mr-2 h-4 w-4 animate-spin" />
                Signing in...
              </>
            ) : (
              "Log in"
            )}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
