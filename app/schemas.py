from pydantic import AliasChoices, BaseModel, Field


class Point(BaseModel):
    lat: float = Field(ge=-85, le=85, validation_alias=AliasChoices("lat", "latitude"), examples=[12.9716])
    lng: float = Field(ge=-180, le=180, validation_alias=AliasChoices("lng", "lon", "longitude"), examples=[77.5946])
