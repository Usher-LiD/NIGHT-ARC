/* The Python overlay owns the complete appliance menu. */
static int appliance_key(v13c1_session *s, unsigned code)
{
    switch (code) {
    case KEY_ENTER: case KEY_KPENTER: case KEY_OK: case KEY_SELECT:
        return open_overlay(s)==0 ? 2 : 0;
    default:
        return 0;
    }
}
