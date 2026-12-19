import { Component, lazy, type ReactNode, Suspense, useEffect } from "react";
import { Route, Routes, useLocation, useNavigate } from "react-router-dom";
import AlertStack from "@/components/AlertStack";
import LoaderOverlay from "@/components/LoaderOverlay";
import ProtectedRoute from "@/components/ProtectedRoute";
import Login from "./pages/Login";
import "./App.css";
const AiStudio = lazy(() => import("./pages/AiStudio"));
const ApiKeys = lazy(() => import("./pages/ApiKeys"));
const Browser = lazy(() => import("./pages/Browser"));
const Dashboard = lazy(() => import("./pages/Dashboard"));
const IDE = lazy(() => import("./pages/IDE"));

class PageBoundary extends Component<{ children: ReactNode }> {
	state = { failed: false };
	static getDerivedStateFromError() {
		return { failed: true };
	}
	render() {
		if (!this.state.failed) return this.props.children;
		return (
			<main
				role="alert"
				className="grid min-h-screen place-content-center gap-4 bg-[#0B1220] text-gray-200"
			>
				<p>This page could not load. Check your connection and try again.</p>
				<button
					type="button"
					className="rounded bg-indigo-600 py-2 text-white"
					onClick={() => window.location.reload()}
				>
					Reload page
				</button>
			</main>
		);
	}
}
function App() {
	const navigate = useNavigate();
	const location = useLocation();

	useEffect(() => {
		const handleUnauthorized = () => {
			if (location.pathname !== "/login") {
				navigate("/login", { replace: true });
			}
		};
		window.addEventListener("auth:unauthorized", handleUnauthorized as EventListener);
		return () => {
			window.removeEventListener("auth:unauthorized", handleUnauthorized as EventListener);
		};
	}, [navigate, location.pathname]);

	return (
		<>
			<LoaderOverlay />
			<AlertStack />
			<PageBoundary key={location.pathname}>
				<Suspense
					fallback={
						<div role="status" className="p-4">
							Loading…
						</div>
					}
				>
					<Routes>
						<Route path="/login" element={<Login />} />
						<Route
							path="/"
							element={
								<ProtectedRoute>
									<Dashboard />
								</ProtectedRoute>
							}
						/>
						<Route
							path="/ide"
							element={
								<ProtectedRoute>
									<IDE />
								</ProtectedRoute>
							}
						/>
						<Route
							path="/ai"
							element={
								<ProtectedRoute>
									<AiStudio />
								</ProtectedRoute>
							}
						/>
						<Route
							path="/browser"
							element={
								<ProtectedRoute>
									<Browser />
								</ProtectedRoute>
							}
						/>
						<Route
							path="/keys"
							element={
								<ProtectedRoute>
									<ApiKeys />
								</ProtectedRoute>
							}
						/>
					</Routes>
				</Suspense>
			</PageBoundary>
		</>
	);
}

export default App;
