import { createRoot } from 'react-dom/client';
import Cases from './cases.jsx';
import Case from './case.jsx';

const id = /^\/deals\/([^/]+)\/?$/.exec(location.pathname)?.[1];
createRoot(document.getElementById('root')).render(id ? <Case id={decodeURIComponent(id)} /> : <Cases />);
