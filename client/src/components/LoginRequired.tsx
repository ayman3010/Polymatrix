import { useState } from "react";
import { Lock } from "lucide-react";
import { Button } from "@/components/ui/button";
import SignInDialog from "@/components/SignInDialog";
import SignUpDialog from "@/components/SignUpDialog";

interface LoginRequiredProps {
  title: string;
}

export default function LoginRequired({ title }: LoginRequiredProps) {
  const [signInOpen, setSignInOpen] = useState(false);
  const [signUpOpen, setSignUpOpen] = useState(false);
  // The page reads the session from localStorage on mount, so reload once the session exists.
  const onSuccess = () => window.location.reload();

  return (
    <div className="max-w-md mx-auto my-16 rounded-xl border border-border bg-card p-8 text-center max-sm:my-0 max-sm:min-h-[60vh] max-sm:flex max-sm:flex-col max-sm:justify-center max-sm:bg-transparent max-sm:px-4" data-testid="panel-login-required">
      <Lock className="h-6 w-6 mx-auto text-muted-foreground mb-4" />
      <h1 className="text-xl font-semibold mb-6 max-sm:text-[22px] max-sm:font-bold max-sm:mb-6">{title}</h1>
      <div className="flex justify-center gap-2 max-sm:flex-col max-sm:[&>button]:h-12 max-sm:[&>button]:rounded-full max-sm:[&>button]:text-[17px]">
        <Button onClick={() => setSignInOpen(true)} data-testid="button-login-required-sign-in">Log in</Button>
        <Button variant="outline" onClick={() => setSignUpOpen(true)}>Sign up</Button>
      </div>
      <SignInDialog open={signInOpen} onOpenChange={setSignInOpen} onSuccess={onSuccess} />
      <SignUpDialog open={signUpOpen} onOpenChange={setSignUpOpen} onSuccess={onSuccess} />
    </div>
  );
}
