import { createRoot } from 'react-dom/client';
import Embedded from './embed.jsx';

// The workspace page (app/templates/workspace.html) leaves #wb-root for the grid; the rest of the page is
// drawn by the server.
const root = document.getElementById('wb-root');
if (root) createRoot(root).render(<Embedded id={root.dataset.deal} first={root.dataset.gotoFirst || ''} />);
