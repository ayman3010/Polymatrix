import Navbar from "@/components/Navbar";
import { NotFoundGlitch } from "@/components/beui/not-found/glitch";

export default function NotFound() {
  return (
    <div className="min-h-screen bg-background text-foreground">
      <Navbar />
      <NotFoundGlitch
        className="min-h-[60vh]"
        title="Page not found"
        description=""
        homeLabel="Home"
        browseHref="/markets"
        browseLabel="Markets"
      />
    </div>
  );
}
