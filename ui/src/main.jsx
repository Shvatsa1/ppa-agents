import { createRoot } from 'react-dom/client';
import App from './app/app.jsx';

// app/templates/react.html: the whole workbench is drawn here, apart from the evidence drawer beside it.
const root = document.getElementById('root');
if (root) createRoot(root).render(<App logo={root.dataset.logo || ''} />);
