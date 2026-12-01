export const mockCookieState = {
  token: "",
};

export async function cookies() {
  return {
    get: (name: string) =>
      name === "gbc_session" && mockCookieState.token
        ? { name, value: mockCookieState.token }
        : undefined,
  };
}
