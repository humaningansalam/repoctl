import { loadProjection } from "../src";

const competingLexicalEvidence = 'atomic event batch projection invalid rollback no partial state '.repeat(3);
void competingLexicalEvidence;
loadProjection();
